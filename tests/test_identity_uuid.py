"""Per-identity Mach-O LC_UUID regression tests.

Every launcher used to be signed from one cached build, so all of them shared the
linker's LC_UUID. macOS Local Network privacy caches LC_UUID -> signing identifier
and keeps the first identifier it saw, so a project that moved (new path hash ->
new identifier) was still looked up under its old identity and Allow never took
(hav-assistant, 2026-11-11). Each identity now gets its own deterministic LC_UUID,
patched in before signing.

Also pinned here: signed-cache entries written before the change are restored
verbatim (no forced re-grant on launchers that work today), and `--rebuild`
moves one venv onto its per-identity UUID.

macOS only — off Darwin `wrap` is a plain symlink.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"


def _fake_venv(root: Path, prompt: str) -> Path:
    venv = root / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = /usr/bin\nprompt = '{prompt}'\n")
    return venv


def _otool_uuid(binary: Path) -> str:
    """LC_UUID as otool sees it (independent of our own parser)."""
    out = subprocess.run(
        ["/usr/bin/otool", "-l", str(binary)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    m = re.search(r"cmd LC_UUID\n\s*cmdsize \d+\n\s*uuid (\S+)", out)
    if not m:
        raise AssertionError(f"no LC_UUID in otool output for {binary}")
    return m.group(1)


def _codesign_info(binary: Path) -> dict[str, str]:
    res = subprocess.run(
        ["/usr/bin/codesign", "-dvvv", str(binary)],
        capture_output=True,
        text=True,
        check=False,
    )
    info: dict[str, str] = {}
    for line in (res.stderr + res.stdout).splitlines():
        key, sep, value = line.partition("=")
        if sep:
            info.setdefault(key.strip(), value.strip())
    return info


def _codesign_verifies(binary: Path) -> bool:
    return (
        subprocess.run(
            ["/usr/bin/codesign", "--verify", "--strict", str(binary)],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


@unittest.skipUnless(sys.platform == "darwin", "wrap only signs on macOS")
class IdentityUuidTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tcc-venv-uuid."))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cache = self.tmp / "cache"
        self.env = {
            **os.environ,
            "PYTHONPATH": str(SRC),
            "TCC_VENV_CACHE": str(self.cache),
        }

    def _wrap(self, venv: Path, *extra: str) -> str:
        res = subprocess.run(
            [sys.executable, "-m", "tcc_venv.cli", "wrap", *extra, str(venv)],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def _identifier(self, wrap_output: str) -> str:
        m = re.search(r"identifier: (\S+)", wrap_output)
        assert m, wrap_output
        return m.group(1)

    def _unsigned_uuid(self) -> str:
        (unsigned,) = (self.cache / "unsigned").rglob("*.bin")
        return _otool_uuid(unsigned)

    def test_two_identities_from_one_build_get_distinct_uuids(self) -> None:
        a = _fake_venv(self.tmp / "a", "alpha")
        b = _fake_venv(self.tmp / "b", "beta")
        id_a = self._identifier(self._wrap(a))
        id_b = self._identifier(self._wrap(b))
        bin_a = a / "bin" / "python-tcc-alpha"
        bin_b = b / "bin" / "python-tcc-beta"

        build_uuid = self._unsigned_uuid()
        uuid_a, uuid_b = _otool_uuid(bin_a), _otool_uuid(bin_b)
        self.assertNotEqual(uuid_a, uuid_b)
        self.assertNotEqual(uuid_a, build_uuid)
        self.assertNotEqual(uuid_b, build_uuid)

        for binary, identifier in ((bin_a, id_a), (bin_b, id_b)):
            self.assertTrue(_codesign_verifies(binary), binary)
            self.assertEqual(_codesign_info(binary)["Identifier"], identifier)

    def test_rewrap_reproduces_identical_bytes(self) -> None:
        venv = _fake_venv(self.tmp / "p", "proj")
        self._wrap(venv)
        binary = venv / "bin" / "python-tcc-proj"
        first = binary.read_bytes()
        first_cdhash = _codesign_info(binary)["CDHash"]

        binary.unlink()  # what `uv sync` recreating the venv does to it
        self._wrap(venv)
        self.assertEqual(binary.read_bytes(), first)
        self.assertEqual(_codesign_info(binary)["CDHash"], first_cdhash)

    def test_uuid_is_deterministic_per_identifier(self) -> None:
        """Same identifier, cold cache both times -> same UUID and same bytes, so a
        lost cache does not cost a re-grant either."""
        venv = _fake_venv(self.tmp / "d", "det")
        self._wrap(venv)
        binary = venv / "bin" / "python-tcc-det"
        first, first_uuid = binary.read_bytes(), _otool_uuid(binary)

        shutil.rmtree(self.cache)
        binary.unlink()
        self._wrap(venv)
        self.assertEqual(_otool_uuid(binary), first_uuid)
        self.assertEqual(binary.read_bytes(), first)

    def test_legacy_cache_entry_is_restored_unchanged(self) -> None:
        """A signed-cache entry from before per-identity UUIDs (signed straight from
        the shared build) must keep being used, byte for byte: those launchers hold
        grants today. Only --rebuild moves them to the per-identity UUID."""
        venv = _fake_venv(self.tmp / "l", "legacy")
        identifier = self._identifier(self._wrap(venv))
        binary = venv / "bin" / "python-tcc-legacy"
        (signed_entry,) = (self.cache / "signed").iterdir()

        # Forge the old behaviour: the unsigned build, signed as-is.
        (unsigned,) = (self.cache / "unsigned").rglob("*.bin")
        legacy = self.tmp / "legacy.bin"
        shutil.copyfile(unsigned, legacy)
        subprocess.run(
            [
                "/usr/bin/codesign",
                "--force",
                "--sign",
                "-",
                "--identifier",
                identifier,
                str(legacy),
            ],
            capture_output=True,
            check=True,
        )
        shutil.copyfile(legacy, signed_entry)
        legacy_bytes = legacy.read_bytes()
        build_uuid = self._unsigned_uuid()

        binary.unlink()
        out = self._wrap(venv)
        self.assertEqual(binary.read_bytes(), legacy_bytes)
        self.assertEqual(_otool_uuid(binary), build_uuid)
        self.assertIn("shared build UUID", out)

        out = self._wrap(venv, "--rebuild")
        self.assertNotEqual(_otool_uuid(binary), build_uuid)
        self.assertIn("(per-identity)", out)
        self.assertTrue(_codesign_verifies(binary))
        self.assertEqual(_codesign_info(binary)["Identifier"], identifier)
        # --rebuild refreshed the cache, so the next plain re-wrap keeps it.
        self.assertEqual(signed_entry.read_bytes(), binary.read_bytes())


if __name__ == "__main__":
    unittest.main()
