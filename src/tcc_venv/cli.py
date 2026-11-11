"""tcc-venv — install a stable, codesigned TCC launcher into a uv/venv.

See AGENTS.md for the design. In short: on macOS each wrapped venv gets

    <venv>/bin/python-tcc-<project>   # signed trampoline (stable per-project identity)
    <venv>/bin/python-tcc -> python-tcc-<project>   # uniform shim used in shebangs/control

so TCC attributes Full Disk Access / Automation to `python-tcc-<project>` instead of
the moving Homebrew-uv / version-pinned-python paths. On non-macOS, `python-tcc` is a
plain symlink to `python` (no TCC, pure passthrough).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

IS_MACOS = sys.platform == "darwin"
CACHE_DIR = Path(os.environ.get("TCC_VENV_CACHE", Path.home() / ".cache" / "tcc-venv"))
SOURCE = Path(__file__).with_name("trampoline.c")

# Generic, non-personal default. The reverse-DNS-ish form is only a codesign
# identifier string; override per-org with --identifier-prefix / the env var.
DEFAULT_IDENTIFIER_PREFIX = "local.tcc-venv"
CFLAGS = ["-Wall", "-Wextra", "-O2"]

# Trampoline env contract (kept in sync with trampoline.c).
EXEC_MODE_ENV = "TCC_VENV_EXEC"  # run an explicit command under our identity
CHDIR_ENV = "TCC_VENV_CHDIR"  # cwd for the child (1 = project root, or a path)

# Overlapping invocations are normal (several launchd daemons sharing a venv all
# start in the same second at boot), so an install that loses a race retries.
INSTALL_ATTEMPTS = 4

# Namespace for the per-identity Mach-O LC_UUID (uuid5 of a fixed name, frozen
# here). Changing it changes every freshly signed launcher's cdhash — don't.
LC_UUID_NAMESPACE = uuid.UUID("269ff3a0-fc7c-55ff-99e9-3b50e8dd0d59")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


class _SignFailed(Exception):
    """codesign refused. Retryable: under concurrency it is usually transient."""


def _die(msg: str, code: int = 1) -> NoReturn:
    print(f"tcc-venv: {msg}", file=sys.stderr)
    raise SystemExit(code)


@contextmanager
def _staged(dest: Path) -> Generator[Path]:
    """Yield a private staging path beside `dest`, removed on the way out.

    The name MUST be unique per process. A fixed one (plus the unlink below) made
    two concurrent installs delete each other's half-written file; the loser died
    either in `codesign` or on `os.replace`, and it cost a boot (2026-07-31).
    Applies to every staging path, including the ones in the machine-wide cache,
    where the peer racing you is an unrelated project."""
    fd, name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def _retry_backoff(attempt: int) -> None:
    """Exponential, with a per-process offset so two racing peers desynchronise
    instead of colliding again in lockstep. Worst case ≈0.7 s before we give up."""
    time.sleep(0.05 * (2**attempt) * (1 + (os.getpid() % 16) / 16))


def _tool(name: str) -> str:
    """Resolve a build tool, preferring the system copy in /usr/bin over $PATH
    so a shadowed `codesign`/`cc` can't slip into a security-sensitive launcher."""
    system = Path("/usr/bin") / name
    if system.exists():
        return str(system)
    found = shutil.which(name)
    if found:
        return found
    _die(f"required tool not found: {name}")


def _cc() -> str:
    """C compiler. Prefer $CC, then the absolute /usr/bin/cc — the system driver
    shim that auto-injects the active SDK sysroot (the bare `xcrun --find cc`
    toolchain clang does not, so it can't find <errno.h>). Fall back to $PATH."""
    env_cc = os.environ.get("CC")
    if env_cc:
        return env_cc
    if Path("/usr/bin/cc").exists():
        return "/usr/bin/cc"
    found = shutil.which("cc")
    if not found:
        _die("no C compiler (cc) found — install Xcode command line tools.")
    return found


def _venv_dir(arg: str | None) -> Path:
    """Resolve the target venv. Defaults to ./.venv, accepts a venv or its bin/."""
    candidate = Path(arg).expanduser() if arg else Path.cwd() / ".venv"
    candidate = candidate.resolve()
    if candidate.name == "bin":
        candidate = candidate.parent
    if not (candidate / "pyvenv.cfg").exists():
        _die(f"{candidate} is not a venv (no pyvenv.cfg). Run `uv sync` first.")
    return candidate


def _project_name(venv: Path) -> str:
    """Friendly project name: pyvenv.cfg `prompt`, else the venv's parent dir name."""
    name = ""
    cfg = venv / "pyvenv.cfg"
    for line in cfg.read_text().splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            if key.strip() == "prompt":
                name = value.strip().strip("'\"")
                break
    if not name:
        name = venv.parent.name
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-._") or "venv"
    return slug


def _identifier_prefix(args: argparse.Namespace) -> str:
    return (
        getattr(args, "identifier_prefix", None)
        or os.environ.get("TCC_VENV_IDENTIFIER_PREFIX")
        or DEFAULT_IDENTIFIER_PREFIX
    )


def _identity(venv: Path, prefix: str) -> tuple[str, str]:
    """(filename, identifier). Identifier includes a hash of the venv realpath so
    two projects with the same friendly name never share a TCC grant (Codex #6)."""
    name = _project_name(venv)
    digest = hashlib.sha256(str(venv).encode()).hexdigest()[:8]
    return f"python-tcc-{name}", f"{prefix}.{name}.{digest}"


def _arch() -> str:
    return platform.machine() or "unknown"


def _source_tag() -> str:
    """A short hash of the trampoline source + compiler flags. Two tcc-venv versions
    with different trampoline bytes get different tags, so the per-arch unsigned and
    per-identity signed caches both bust on a real source change (Codex #3: mtime is
    unreliable across reinstalls)."""
    return hashlib.sha256(
        SOURCE.read_bytes() + b"\0" + " ".join(CFLAGS).encode()
    ).hexdigest()[:16]


def _build_unsigned() -> Path:
    """Compile the trampoline; cache the unsigned binary keyed by the source tag.

    This cache is machine-wide and the key depends only on the trampoline source,
    so the process racing you here is any other project's `tcc-venv` — not just
    another run against your venv. Hence the private staging path."""
    key = _source_tag()
    out = CACHE_DIR / "unsigned" / _arch() / f"{key}.bin"
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    with _staged(out) as tmp:
        subprocess.run([_cc(), *CFLAGS, str(SOURCE), "-o", str(tmp)], check=True)
        os.replace(tmp, out)
    return out


# --------------------------------------------------------------------------- #
# per-identity Mach-O LC_UUID
# --------------------------------------------------------------------------- #
#
# The linker stamps one LC_UUID per build, so originally every launcher signed
# from the same cached build shared it. macOS Local Network privacy
# (NetworkExtension) caches LC_UUID -> signing identifier and keeps the FIRST
# identifier it saw: after a project moved (new path hash -> new identifier) its
# launcher was still looked up as the old identifier, and Allow never matched
# (hav-assistant, 2026-11-11). So each identity now gets its own LC_UUID, derived
# from the identifier and patched in before codesigning. Signed-cache entries that
# predate this are restored unchanged (no forced re-grant); a cache miss or
# `wrap --rebuild` produces the per-identity UUID.

_MH_MAGIC = 0xFEEDFACE
_MH_MAGIC_64 = 0xFEEDFACF
_FAT_MAGIC = 0xCAFEBABE
_FAT_MAGIC_64 = 0xCAFEBABF
_LC_UUID = 0x1B


def _thin_uuid_offset(data: bytes | bytearray, base: int) -> tuple[int, int]:
    """(file offset of the 16 LC_UUID bytes, cputype) for the thin little-endian
    Mach-O image starting at `base`."""
    (magic,) = struct.unpack_from("<I", data, base)
    if magic not in (_MH_MAGIC, _MH_MAGIC_64):
        raise ValueError(f"not a little-endian Mach-O image at offset {base}")
    cputype, _, _, ncmds, _ = struct.unpack_from("<iiIII", data, base + 4)
    off = base + (32 if magic == _MH_MAGIC_64 else 28)
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmd == _LC_UUID:
            return off + 8, cputype
        if cmdsize < 8:
            raise ValueError("corrupt Mach-O load command")
        off += cmdsize
    raise ValueError("Mach-O image has no LC_UUID")


def _uuid_offsets(data: bytes | bytearray) -> list[tuple[int, int]]:
    """Every (LC_UUID offset, cputype) in a thin or fat Mach-O."""
    (magic_be,) = struct.unpack_from(">I", data, 0)
    if magic_be in (_FAT_MAGIC, _FAT_MAGIC_64):
        (nfat,) = struct.unpack_from(">I", data, 4)
        slices = []
        pos = 8
        for _ in range(nfat):
            if magic_be == _FAT_MAGIC_64:
                _, _, offset, _, _, _ = struct.unpack_from(">iiQQII", data, pos)
                pos += 32
            else:
                _, _, offset, _, _ = struct.unpack_from(">iiIII", data, pos)
                pos += 20
            slices.append(_thin_uuid_offset(data, offset))
        return slices
    return [_thin_uuid_offset(data, 0)]


def _identity_uuid(identifier: str, cputype: int) -> uuid.UUID:
    """Deterministic per-identity LC_UUID. Includes the CPU type so the slices of a
    universal binary stay distinct, as the linker's own UUIDs are."""
    return uuid.uuid5(LC_UUID_NAMESPACE, f"{identifier}\0{cputype}")


def _with_identity_uuid(data: bytes, identifier: str) -> bytes:
    """`data` with every LC_UUID replaced by the identity's own. Invalidates any
    existing signature (the arm64 linker ad-hoc signs), so codesign must follow."""
    out = bytearray(data)
    for off, cputype in _uuid_offsets(out):
        out[off : off + 16] = _identity_uuid(identifier, cputype).bytes
    return bytes(out)


def _uuid_report(path: Path, identifier: str) -> str:
    """The binary's LC_UUID(s), flagged per-identity or shared-build."""
    try:
        data = path.read_bytes()
        offsets = _uuid_offsets(data)
    except (OSError, ValueError, struct.error) as e:
        return f"? ({e})"
    actual = [uuid.UUID(bytes=data[o : o + 16]) for o, _ in offsets]
    expected = [_identity_uuid(identifier, c) for _, c in offsets]
    shown = ", ".join(str(u).upper() for u in actual)
    if actual == expected:
        return f"{shown} (per-identity)"
    return (
        f"{shown} (shared build UUID — macOS Local Network may attribute it to "
        "another identity; `wrap --rebuild` fixes it, then re-grant once)"
    )


def _codesign_show(path: Path) -> dict[str, str]:
    # check=False: an unsigned/absent binary is a normal answer here, not an error.
    res = subprocess.run(
        [_tool("codesign"), "-dvvv", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    info: dict[str, str] = {}
    for line in (res.stderr + res.stdout).splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            info.setdefault(key.strip(), value.strip())
    return info


def _cdhash(path: Path) -> str:
    return _codesign_show(path).get("CDHash", "?")


def _verify(path: Path, identifier: str) -> bool:
    """A signed binary is good only if it passes codesign --verify, carries the
    expected identifier, and has a real cdhash (Codex #5)."""
    # check=False: a failed verify is the question being asked, not an exception.
    res = subprocess.run(
        [_tool("codesign"), "--verify", "--strict", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return False
    info = _codesign_show(path)
    return info.get("Identifier") == identifier and info.get("CDHash", "?") not in (
        "",
        "?",
    )


def _atomic_install(
    installed: Path, source: Path, identifier: str, *, sign: bool
) -> bool:
    """Stage `source` into a private temp file beside `installed`, optionally
    codesign it, verify it, then atomically swap it in (Codex #4 — never expose an
    unsigned or half-written binary). Returns False if the result fails
    verification; raises _SignFailed if codesign itself refused. Both are
    retryable by the caller, because under concurrency both are usually
    transient."""
    with _staged(installed) as tmp:
        if sign:
            # A fresh signature gets the identity's own LC_UUID; a restore copies
            # the cached signed bytes verbatim (whatever UUID they carry).
            try:
                tmp.write_bytes(_with_identity_uuid(source.read_bytes(), identifier))
            except (ValueError, struct.error) as e:
                _die(f"cannot set the per-identity LC_UUID in {source}: {e}")
        else:
            shutil.copyfile(source, tmp)
        tmp.chmod(0o755)
        if sign:
            # Capture codesign's chatter (e.g. "replacing existing signature",
            # which arm64 always emits — the linker ad-hoc signs at link time);
            # surface it only if signing actually fails.
            res = subprocess.run(
                [
                    _tool("codesign"),
                    "--force",
                    "--sign",
                    "-",
                    "--identifier",
                    identifier,
                    str(tmp),
                ],
                capture_output=True,
                text=True,
                check=False,  # handled below, so the stderr can be surfaced
            )
            if res.returncode != 0:
                raise _SignFailed(
                    f"codesign failed for {installed}:\n{res.stderr.strip()}"
                )
        if not _verify(tmp, identifier):
            return False
        os.replace(tmp, installed)
        return True


def _symlink(link: Path, target: str) -> None:
    """Point `link` at `target` atomically.

    Never unlink-then-create: that leaves a window in which `python-tcc` does not
    exist, and a daemon exec'ing the shim right then dies with ENOENT even though
    every writer succeeded. rename(2) over an existing symlink is atomic and does
    not follow the link."""
    if link.is_symlink() and os.readlink(link) == target:
        return
    tmp = link.with_name(f".{link.name}.{os.getpid()}.lnk")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    try:
        os.replace(tmp, link)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #


def _install_is_current(installed: Path, signed_cache: Path, identifier: str) -> bool:
    """True if `installed` is already byte-for-byte what we would write, and valid.
    Cheap (the binary is ~50 KB) and lets the common case skip all filesystem
    writes — the narrower the write window, the less there is to race over."""
    if not installed.exists() or not signed_cache.exists():
        return False
    if installed.stat().st_size != signed_cache.stat().st_size:
        return False
    if installed.read_bytes() != signed_cache.read_bytes():
        return False
    return _verify(installed, identifier)


def _ensure_installed(
    venv: Path, prefix: str, *, source_tag: str, arch: str, rebuild: bool = False
) -> tuple[Path, bool]:
    """Build/sign/cache the trampoline for `venv` and install it (idempotent, macOS).
    Returns (installed_path, fresh) where fresh is True if we had to build+sign anew
    (a new cdhash → FDA re-grant) rather than restoring identical cached bytes.

    The signed cache is keyed by identifier + arch + source tag: re-wrap after
    `uv sync` restores byte-identical bytes (grant persists), but upgrading tcc-venv to
    a changed trampoline busts the cache → fresh build+sign → new cdhash (a one-time
    re-grant, which a genuinely different binary requires anyway). Arch is in the key
    because signed bytes are arch-specific. The restore is verified, not trusted, so a
    corrupt/mismatched cache falls through to a fresh build (Codex #5).

    Concurrency-safe: already-correct installs short-circuit without writing, every
    staging path is private to this process, and a lost race is retried."""
    bindir = venv / "bin"
    filename, identifier = _identity(venv, prefix)
    installed = bindir / filename
    signed_cache = CACHE_DIR / "signed" / f"{identifier}.{arch}.{source_tag}"

    # Fast path: the overwhelmingly common case is re-running against a venv that is
    # already correctly wrapped (every `tcc-venv run`, every boot). Doing no writes
    # at all there means there is nothing for a concurrent peer to race with.
    if not rebuild and _install_is_current(installed, signed_cache, identifier):
        _symlink(bindir / "python-tcc", filename)
        return installed, False

    last_error = ""
    for attempt in range(INSTALL_ATTEMPTS):
        try:
            restored = False
            if signed_cache.exists() and not rebuild:
                restored = _atomic_install(
                    installed, signed_cache, identifier, sign=False
                )
            if not restored:
                unsigned = _build_unsigned()
                if not _atomic_install(installed, unsigned, identifier, sign=True):
                    raise _SignFailed(f"codesign verification failed for {installed}")
                signed_cache.parent.mkdir(parents=True, exist_ok=True)
                with _staged(signed_cache) as cache_tmp:
                    shutil.copyfile(installed, cache_tmp)
                    os.replace(cache_tmp, signed_cache)

            _symlink(bindir / "python-tcc", filename)
            return installed, not restored
        except (OSError, _SignFailed) as e:
            last_error = str(e)
            if attempt < INSTALL_ATTEMPTS - 1:
                _retry_backoff(attempt)
    _die(
        f"install failed for {installed} after {INSTALL_ATTEMPTS} attempts: {last_error}"
    )


def cmd_wrap(args: argparse.Namespace) -> None:
    prefix = _identifier_prefix(args)
    # Compute once so every venv in a single invocation is keyed consistently, even
    # if the source were edited mid-run.
    source_tag = _source_tag()
    arch = _arch()
    for raw in args.venv or [None]:
        venv = _venv_dir(raw)
        shim = venv / "bin" / "python-tcc"

        if not IS_MACOS:
            _symlink(shim, "python")
            print(f"{shim} -> python   (non-macOS passthrough)")
            continue

        installed, _ = _ensure_installed(
            venv, prefix, source_tag=source_tag, arch=arch, rebuild=args.rebuild
        )
        _, identifier = _identity(venv, prefix)

        print(f"wrapped {venv}")
        print(f"  binary:     {installed}")
        print(f"  shim:       {shim} -> {installed.name}")
        print(f"  identifier: {identifier}")
        print(f"  cdhash:     {_cdhash(installed)}")
        print(f"  uuid:       {_uuid_report(installed, identifier)}")
        print("  run your app through this stable binary (not uv/uvx), e.g.:")
        print(f"    {installed} your_app.py")
        print(f"    {installed} -m your_module")
        print(
            "  set TCC_VENV_CHDIR=1 to run from the project root (or a path to cd there)"
        )
    if IS_MACOS:
        print(
            "\nGrant the binary Full Disk Access ONCE:\n"
            "  System Settings -> Privacy & Security -> Full Disk Access -> add the\n"
            "  python-tcc-<project> binary above. Automation/EventKit prompts appear\n"
            "  on first use. Re-running `tcc-venv wrap` after `uv sync` restores the\n"
            "  identical identity, so the grant persists. Upgrading tcc-venv to a new\n"
            "  trampoline changes the cdhash — you'll re-grant once when that happens."
        )


def cmd_status(args: argparse.Namespace) -> None:
    venv = _venv_dir(args.venv)
    shim = venv / "bin" / "python-tcc"
    if not shim.is_symlink():
        print(f"{venv}: not wrapped")
        return
    target = os.readlink(shim)
    print(f"{venv}")
    print(f"  shim:   {shim} -> {target}")
    real = venv / "bin" / target
    if IS_MACOS and real.exists():
        _, identifier = _identity(venv, _identifier_prefix(args))
        info = _codesign_show(real)
        actual = info.get("Identifier", "?")
        print(f"  binary: {real}")
        print(f"  cdhash: {info.get('CDHash', '?')}")
        print(f"  expect: {identifier}")
        print(f"  actual: {actual}")
        print(f"  uuid:   {_uuid_report(real, identifier)}")
        ok = _verify(real, identifier)
        print(f"  verify: {'ok' if ok else 'MISMATCH (re-run `tcc-venv wrap`)'}")


def _run_venv(arg: str | None) -> Path:
    """Resolve the venv for `run`: an explicit --venv, else the nearest `.venv`
    (with a pyvenv.cfg) walking up from the cwd. Pass --venv for split layouts or
    when launched with an unpredictable cwd (e.g. from a shebang)."""
    if arg:
        return _venv_dir(arg)
    cur = Path.cwd().resolve()
    for d in (cur, *cur.parents):
        if (d / ".venv" / "pyvenv.cfg").exists():
            return d / ".venv"
    _die("run: no .venv found from cwd upward — pass --venv DIR")


def cmd_run(args: argparse.Namespace) -> NoReturn:
    """Wrap-on-demand, then exec a command under the stable signed identity.
    `tcc-venv run [--cd-to-project] [--venv DIR] CMD...` — CMD runs with this venv's
    python-tcc as the TCC-responsible parent (works under any launcher via the
    trampoline's disclaim bootstrap). The command may be `uv run …`, a script, etc."""
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":  # tolerate an explicit separator
        cmd = cmd[1:]
    if not cmd:
        _die("run: no command given (usage: tcc-venv run [opts] CMD ...)")

    # Resolve the program to an absolute path — the trampoline execs by path (no PATH
    # search) and may chdir before exec, so a relative program would break.
    prog = str(Path(cmd[0]).resolve()) if "/" in cmd[0] else shutil.which(cmd[0])
    if not prog or not Path(prog).exists():
        _die(f"run: command not found: {cmd[0]}")

    if not IS_MACOS:  # no TCC: just exec the command directly, no trampoline
        try:
            os.execv(prog, [prog, *cmd[1:]])
        except OSError as e:
            _die(f"run: exec failed for {prog}: {e}")

    venv = _run_venv(args.venv)
    installed, fresh = _ensure_installed(
        venv, _identifier_prefix(args), source_tag=_source_tag(), arch=_arch()
    )
    if fresh:
        print(f"tcc-venv: installed {installed}", file=sys.stderr)
        print(
            "tcc-venv: grant it Full Disk Access once — System Settings -> "
            "Privacy & Security -> Full Disk Access",
            file=sys.stderr,
        )

    env = dict(os.environ)
    env[EXEC_MODE_ENV] = "1"
    if args.cd_to_project:
        env[CHDIR_ENV] = "1"
    try:
        os.execve(str(installed), [str(installed), prog, *cmd[1:]], env)
    except OSError as e:
        _die(f"run: exec failed for {installed}: {e}")


def _add_prefix_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--identifier-prefix",
        default=None,
        help="codesign identifier prefix (default: $TCC_VENV_IDENTIFIER_PREFIX or "
        f"{DEFAULT_IDENTIFIER_PREFIX!r}); identifier is <prefix>.<project>.<hash8>",
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="tcc-venv",
        description="Install a stable codesigned TCC launcher into a uv/venv.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_wrap = sub.add_parser("wrap", help="install python-tcc into a venv (idempotent)")
    p_wrap.add_argument("venv", nargs="*", help="venv dir(s); default ./.venv")
    p_wrap.add_argument(
        "--rebuild",
        action="store_true",
        help="force a fresh build+sign (new cdhash — needs re-granting FDA)",
    )
    _add_prefix_arg(p_wrap)
    p_wrap.set_defaults(func=cmd_wrap)

    p_status = sub.add_parser("status", help="show the wrapper installed in a venv")
    p_status.add_argument("venv", nargs="?", help="venv dir; default ./.venv")
    _add_prefix_arg(p_status)
    p_status.set_defaults(func=cmd_status)

    p_run = sub.add_parser(
        "run",
        help="wrap-on-demand, then run a command under the stable TCC identity",
    )
    p_run.add_argument(
        "--venv", help="venv dir (default: nearest .venv from cwd upward)"
    )
    p_run.add_argument(
        "--cd-to-project",
        action="store_true",
        help="run the command from the project root (the venv's parent)",
    )
    _add_prefix_arg(p_run)
    p_run.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="the command to run, e.g. `uv run --frozen server.py` or `-m mymod`",
    )
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
