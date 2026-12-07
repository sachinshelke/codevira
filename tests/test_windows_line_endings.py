"""Shell scripts must be checked out with LF, whatever ``core.autocrlf`` says.

Git for Windows defaults to CRLF, and bash then reads ``set -e\r``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(REPO), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        pytest.skip("not a git checkout")
    return proc.stdout


def test_shell_scripts_are_pinned_to_lf():
    scripts = _git("ls-files", "*.sh", "scripts/codevira-memory").split()
    assert len(scripts) > 5
    attrs = _git("check-attr", "eol", "--", *scripts).splitlines()

    assert [line for line in attrs if not line.endswith(": eol: lf")] == []
