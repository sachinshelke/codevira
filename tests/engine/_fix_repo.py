"""A git repo holding one fix commit, for tests of line-level revert checks."""

from __future__ import annotations

import subprocess
from pathlib import Path

BEFORE_FIX = "def ship(qty, count):\n    return qty - count\n"

GUARD = '    if count > qty:\n        raise ValueError("only some in stock")\n'

AFTER_FIX = (
    "def ship(qty, count):\n"
    "    # never sell what we do not have\n"
    f"{GUARD}"
    "    return qty - count\n"
)

#: The lines the fix commit added that say something on their own.
GUARD_LINES = frozenset({"if count > qty:", 'raise ValueError("only some in stock")'})

DESCRIPTION = "fix: refuse to ship more than in stock"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def make_fix_repo(root: Path) -> tuple[Path, str]:
    """(repo, sha of the fix commit). stock.py holds the fixed code."""
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "core.autocrlf", "false")
    (root / "stock.py").write_text(BEFORE_FIX, encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    (root / "stock.py").write_text(AFTER_FIX, encoding="utf-8", newline="\n")
    _git(root, "commit", "-q", "-am", DESCRIPTION)
    return root, _git(root, "rev-parse", "HEAD")


def fix_record(sha: str) -> dict:
    return {
        "id": 1,
        "file_path": "stock.py",
        "description": DESCRIPTION,
        "source": "git",
        "commit_sha": sha,
        "line_start": 0,
        "line_end": 0,
        "recorded_at": 1.0,
    }
