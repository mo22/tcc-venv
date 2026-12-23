# AGENTS.md — tcc-venv

Project-level instructions and design notes for agents working in this repo.
Tool-agnostic; `CLAUDE.md` is a symlink to this file.

## What this is

`tcc-venv` installs a stable, codesigned **macOS TCC launcher** into a uv/venv so
Full Disk Access / Automation grants survive `uv sync` / Python upgrades and show a
per-project name in the permission dialog.

The core problem: macOS TCC keys privacy grants on the *binary identity* (path +
code-signing identity / cdhash) of the responsible process. A uv/venv `python` lives
at a version-pinned, churning path (`.../cpython-3.12.x-macos.../bin/python3.12`),
so every interpreter upgrade looks like a *different* app to TCC and silently drops
the grant. `tcc-venv` interposes a tiny signed C launcher with a **stable identity**
that the user grants once.

## Layout

```
src/tcc_venv/
  cli.py          # the `tcc-venv` CLI: wrap / run / status. build + codesign + cache logic.
  trampoline.c    # the signed launcher. self-locates its venv, spawns python, forwards signals.
  __init__.py
tests/
  test_concurrency.py  # concurrent-wrap regressions (macOS only, stdlib unittest)
  test_identity_uuid.py  # per-identity LC_UUID + legacy-cache restore (macOS only)
  test_public_content.py  # no internal details in tracked files; sdist allowlist
pyproject.toml    # hatchling; force-includes trampoline.c into the wheel.
```

## How it works

`tcc-venv wrap <venv>` (macOS):

1. Resolve the venv (`pyvenv.cfg` must exist).
2. Derive a friendly name (`pyvenv.cfg` `prompt`, else parent dir) and a
   collision-resistant identifier `<prefix>.<name>.<sha256(realpath)[:8]>`, where
   `<prefix>` defaults to `local.tcc-venv` and is overridable via
   `--identifier-prefix` / `$TCC_VENV_IDENTIFIER_PREFIX`.
3. Compile `trampoline.c` once per arch → cached unsigned binary.
4. Install it as `<venv>/bin/python-tcc-<name>`, replace its Mach-O `LC_UUID` with
   `uuid5(LC_UUID_NAMESPACE, identifier + cputype)`, ad-hoc codesign with
   `--identifier <identifier>`, and cache the **signed bytes** keyed by identifier.
5. Symlink `<venv>/bin/python-tcc -> python-tcc-<name>` (the uniform name used in
   shebangs / process control).

The signed-bytes cache is keyed by `<identifier>.<source-tag>` (source-tag = hash of
`trampoline.c` + CFLAGS). So re-wrap after `uv sync` blows the binary away copies the
**identical bytes** back (cdhash + TCC grant unchanged, immune to codesign-version
drift), but upgrading `tcc-venv` to a *changed* trampoline busts the cache → fresh
build+sign → new cdhash, i.e. a **one-time FDA re-grant** (which a genuinely different
binary requires anyway). Without the source-tag, a stale signed binary would silently
ship after a tool upgrade.

The trampoline:
- self-locates its venv from its own executable path (`_NSGetExecutablePath` +
  `realpath`), **never** trusts `$VIRTUAL_ENV` to pick the interpreter — it only
  *refuses to run* if `$VIRTUAL_ENV` disagrees with the self-located venv.
- **disclaim-self bootstrap (macOS):** on launch (phase A) it re-`posix_spawn`s a
  second copy of *itself* with the private SPI `responsibility_spawnattrs_setdisclaim`
  (the same call LLDB uses so the debuggee owns TCC prompts) + an env guard
  `TCC_VENV_DISCLAIMED=1`. The disclaimed copy (phase B) becomes its **own** TCC
  responsible root — so our stable signed identity owns the grant *regardless of the
  launcher above us* (a GUI app, a terminal, launchd). Without this, a non-disclaiming
  parent's identity (e.g. a GUI app that spawns us) would be the responsible root and
  our identity would be moot. Degrades gracefully: if the SPI is unavailable
  the bootstrap is skipped (= the launchd-only behavior); `TCC_VENV_NO_DISCLAIM=1`
  opts out (for A/B attribution testing).
  - **Why two copies, not one disclaiming spawn of python:** disclaim makes the
    *spawned child* self-responsible. Disclaiming python directly would make
    *python* (the churning interpreter path) the identity. So we disclaim a copy of
    the stable trampoline, which then spawns python *without* disclaim — python
    inherits the trampoline's stable identity by the normal copy-on-spawn rule.
- honors `$TCC_VENV_CHDIR` to set the child's cwd: an absolute path → that dir; any
  other truthy value (e.g. `1`) → the project root (the venv's parent), so a process
  launched with an unpredictable cwd (a GUI app) runs from its repo; unset/`0` →
  untouched. A failed chdir is a hard error.
- **generic-exec mode** (`$TCC_VENV_EXEC=1`, set only by `tcc-venv run`): instead of
  running its own venv python, it execs an explicit command (`argv[1]`, already an
  absolute path from the CLI) under its identity — so `tcc-venv run uv run …` puts the
  stable identity over a `uv run` subtree (the disclaim bootstrap makes uv/python below
  inherit it). The `$VIRTUAL_ENV` guard is skipped in this mode (the command is
  explicit). Both guard envs are consumed so they never leak into the child. Default
  mode (no `$TCC_VENV_EXEC`) is unchanged: venv python only, guard intact.
- `posix_spawn`s `<venv>/bin/python` (falls back to `python3`) and stays the live
  parent (must NOT exec into python, or the child becomes the responsible process
  and loses the grant).
- runs the child in its **own process group** and, when interactive, hands it the
  controlling terminal (`tcsetpgrp`) so terminal-generated signals reach the child
  once — not the wrapper-then-child twice. Forwarded signals are blocked across
  the spawn, and the child is started with a default mask + dispositions
  (`POSIX_SPAWN_SETSIGMASK | SETSIGDEF`) so it actually receives them.
- forwards SIGINT/TERM/HUP/QUIT/USR1/USR2 (directed at the wrapper) to the child's
  process group, propagates exit status (`128 + signo` on signal death).
- **watches its own parent** with kqueue `EVFILT_PROC`/`NOTE_EXIT` (plus a `getppid()`
  re-check to close the register-after-death race) and, when the parent dies, tears
  down its child tree and exits — the safety net for a SIGKILLed parent, which can
  forward nothing. The teardown is layer-aware (see the invariant below): the leaf
  layer escalates SIGTERM → ~3 s → SIGKILL on the payload group; the bootstrap layer
  only SIGTERMs and exits.

On non-macOS the installer just symlinks `python-tcc -> python` (pure passthrough;
the C file still compiles to a plain `execv`).

## Design invariants (don't regress these)

- **Bytes are project-independent.** Identity comes from `codesign --identifier` +
  the on-disk filename, not from the compiled bytes. One cached build → every venv.
- **Determinism over re-signing.** Always prefer copy-back of cached signed bytes;
  only `--rebuild` mints a new cdhash (and forces re-granting FDA).
- **Self-locate, never `$VIRTUAL_ENV`-redirect.** A leaked `$VIRTUAL_ENV` must never
  make this binary run another project's interpreter under this identity.
- **Stay the parent.** Spawn + wait, don't exec, so the python child inherits our
  responsible PID. Note: staying the parent only makes *us* the identity if *we* are
  already self-responsible — which under a non-disclaiming launcher we are not, hence
  the disclaim-self bootstrap. The disclaim flag belongs on the A→B spawn only; the
  B→python spawn must be a plain spawn (disclaiming python = python becomes the
  identity = the churning-path bug).
- **Parent-death teardown is layer-aware; never SIGKILL a trampoline child.** Both
  disclaim layers run the same binary and each leads its own process group, so each
  watches its own parent. When the bootstrap layer's parent dies it must only SIGTERM
  its child and *exit* — SIGKILLing the inner trampoline would kill it before it could
  tear down the `uv run`/python group one layer deeper, re-orphaning the payload (the
  2026-09-24 incident). Exiting lets the inner layer detect the death via its own
  parent watch and escalate to SIGKILL on the payload group it actually parents. Only
  the leaf layer (child = python / the `tcc-venv run` command) SIGKILLs its child
  group. Regression: `tests/test_parent_death.py` — verify by reverting `trampoline.c`
  to before the watch (it re-orphans the tree; the fix leaves nothing behind).
- **Concurrent invocations are the normal case, not an edge case.** Several launchd
  daemons share a venv and all start in the same second at boot. So: every staging
  path goes through `_staged()` and is private to the writing process (a fixed
  `.tmp` name plus `finally: unlink` made two runs delete each other's file and cost
  a boot on 2026-07-31 — v0.2.2); `python-tcc` is swapped with `rename(2)`, never
  unlink-then-create (that leaves a window where the shim does not exist and a third
  daemon exec'ing it gets ENOENT); and an already-correct install short-circuits
  before doing any writes at all. Note `_build_unsigned`'s staging path lives in the
  **machine-wide** cache, so the peer racing you there is an unrelated project — a
  same-venv test cannot see that one.

- **One LC_UUID per identity.** macOS Local Network privacy (NetworkExtension) caches
  `LC_UUID` → signing identifier in `/Library/Preferences/com.apple.networkextension.uuidcache.plist`
  and keeps the first identifier it saw. With one shared build UUID, a moved
  project's launcher kept being attributed to its pre-move identifier and Allow never matched
  (2026-11-11). So a fresh sign patches in a UUID derived from the identifier; a
  restore copies cached signed bytes verbatim. Entries signed before this change keep
  their shared UUID until `wrap --rebuild` (deliberate: no forced re-grant). The UUID
  must stay a pure function of the identifier — never mix in the source tag, a time
  or a path, or a cold rebuild stops reproducing the same bytes.
  `LC_UUID_NAMESPACE` is frozen for the same reason.

## Status / caveats

This relies on **undocumented** TCC responsible-process inheritance and ad-hoc
cdhash determinism that *can* drift across macOS / codesign versions. It does **not**
bypass TCC — the user still grants explicitly in System Settings; it only stabilizes
the identity. Treat as unofficial; verify on the macOS versions you ship to.

**Trust boundary — no command whitelist (deliberate).** The TCC grant belongs to the
*signed binary*, not to any particular command. Whoever can launch that binary inherits
its grant (potentially Full Disk Access): `tcc-venv run X` puts X under the identity, but
so does invoking the binary directly in generic-exec mode (`TCC_VENV_EXEC=1
python-tcc-<project> /bin/sh …`) or just `python-tcc -c '…'`. So a command allowlist in
the *CLI* would be trivially bypassed; a real one would have to be baked into the signed
trampoline, which breaks the "bytes are project-independent" invariant and busts the
cdhash on every policy change. We don't ship one. **Treat write-access to the venv /
ability to launch the shim as equivalent to holding the grant.** If you genuinely need to
constrain what runs under the identity, the right primitive is a macOS
profile/entitlement, not a string whitelist.

Open release work is tracked in `tasks/release-public.md`.

## Conventions

- **The repo is public.** No internal detail in tracked files, `tasks/` included: LAN
  addresses, devices, home paths, internal remotes, session ids, names of private
  projects. Purely internal notes go to the local task store. The sdist
  is an allowlist in `pyproject.toml`. `tests/test_public_content.py` checks the generic
  patterns and the sdist; it cannot know private project or device names.
- Format Python with `uvx ruff format` / `uvx ruff check --fix`.
- No runtime deps (stdlib only). Keep it that way — this is a tiny tool. The tests
  are stdlib `unittest` for the same reason: `python -m unittest discover -s tests`,
  no test dependency to install.
- The trampoline must stay warning-clean under `-Wall -Wextra`.
- A concurrency test that has never been seen failing proves nothing. Re-check it by
  reverting the fix under test — and revert the *staging-path* fix specifically, not
  the retry: the retry alone masks most of the race, so a mutation that leaves it in
  place still passes. Measured on the v0.2.2 suite: fixed tmp name + retry = 1
  failure, fixed tmp name + `INSTALL_ATTEMPTS = 1` = 3 failures, unique tmp name +
  `INSTALL_ATTEMPTS = 1` = green (i.e. unique staging is the load-bearing fix).
- Concurrency tests need a two-different-venvs case: the unsigned build cache
  `~/.cache/tcc-venv/unsigned/` is machine-wide, so the racing peer is another project
  (the most frequent cold-cache failure site in v0.2.1). Any `trampoline.c` change busts
  that cache for every RunAtLoad service at once.
- `<venv>/bin/python-tcc` is replaced by symlink-to-tmp + `os.replace`, never
  unlink-then-symlink (1983 ENOENT windows measured with 4 writers, v0.2.2).
- A fast path hides the path under it: `_install_is_current` made the warm-cache
  concurrency test decorative; the restore path needs its own "delete the binary first"
  test (the post-`uv sync` shape). Check this whenever a fast path is added.
- Compiler: absolute `/usr/bin/cc` (SDK-aware driver shim); `xcrun --find cc` returns the
  bare toolchain clang without the SDK sysroot and fails on `<errno.h>`.
