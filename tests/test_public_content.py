"""The repo is public: no internal detail in tracked files, none in the sdist.

`tasks/` notes once carried a LAN address, an internal git remote, home paths and
session ids, and hatchling's default sdist shipped them to PyPI because it packs
everything that is not gitignored (including untracked files of a local build).

The patterns are generic on purpose: a list of internal names in here would itself
publish them. So project and device names still need a human eye.

Runs on every platform; needs a git checkout (and `uv` for the sdist build).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

INTERNAL = {
    "private IPv4 address": re.compile(
        r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))"
        r"\.\d{1,3}\.\d{1,3}(?![\d.])"
    ),
    "home directory path": re.compile(r"/(?:Users|home)/[A-Za-z0-9_]"),
    "workspace path": re.compile(r"~/[w]orkspace\b"),
    "non-GitHub git remote": re.compile(r"\bgit@(?!github\.com\b)[\w-]+\."),
    "agent session id": re.compile(
        r"\bsession[ :]+(?=[0-9A-Za-z]*\d)[0-9A-Za-z]{8}", re.IGNORECASE
    ),
}

# Everything an sdist may contain, relative to its top directory.
SDIST_FILES = {"LICENSE", "README.md", "pyproject.toml", "PKG-INFO", ".gitignore"}
SDIST_DIRS = ("src/tcc_venv/", "tests/")


def _findings(text: str) -> list[str]:
    return [name for name, pattern in INTERNAL.items() if pattern.search(text)]


@unittest.skipUnless((REPO / ".git").exists(), "needs a git checkout")
class PublicContentTest(unittest.TestCase):
    def test_patterns_match_what_they_name(self) -> None:
        # Assembled at runtime so that this file passes its own check.
        samples = {
            "private IPv4 address": "192." + "168.1.2",
            "home directory path": "/Users" + "/someone/x",
            "workspace path": "~/" + "workspace/x",
            "non-GitHub git remote": "git@" + "git.example.org:a/b.git",
            "agent session id": "session " + "0123abcd",
        }
        for name, sample in samples.items():
            self.assertEqual(_findings(sample), [name])
        self.assertEqual(_findings("git@github.com:a/b.git, session leader"), [])

    def test_tracked_files_have_no_internal_details(self) -> None:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=REPO, check=True, capture_output=True
        ).stdout.decode()
        files = [REPO / name for name in out.split("\0") if name]
        self.assertTrue(files)
        # File, line and kind only: the message must not repeat the value.
        found = [
            f"{path.relative_to(REPO)}:{number}: {kind}"
            for path in files
            if path.is_file()
            for number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1
            )
            for kind in _findings(line)
        ]
        self.assertEqual(found, [])

    @unittest.skipUnless(shutil.which("uv"), "needs uv")
    def test_sdist_ships_only_the_package_and_its_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                ["uv", "build", "--sdist", "--out-dir", tmp, str(REPO)],
                check=True,
                capture_output=True,
            )
            (sdist,) = Path(tmp).glob("*.tar.gz")
            with tarfile.open(sdist) as tar:
                names = {n.partition("/")[2] for n in tar.getnames()}
        self.assertIn("src/tcc_venv/trampoline.c", names)
        self.assertIn("src/tcc_venv/cli.py", names)
        extra = {n for n in names - SDIST_FILES if not n.startswith(SDIST_DIRS)}
        self.assertEqual(extra, set())


if __name__ == "__main__":
    unittest.main()
