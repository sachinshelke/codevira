"""File names git escapes by default must still reach enforcement.

Git prints ``src/naïve.py`` as ``"src/na\303\257ve.py"`` unless asked for raw
output (``-z``). A quoted name matches no locked decision.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mcp_server.engine.wiring import git_hooks


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    _git(root.parent, "init", "-q", str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "core.quotepath", "true")  # git's default
    (root / "src" / "naïve.py").write_text("RATE = 1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")

    monkeypatch.setenv("CODEVIRA_PROJECT_DIR", str(root))
    monkeypatch.setenv("CODEVIRA_AUTO_ADOPT", "1")
    monkeypatch.chdir(root)
    monkeypatch.delenv("CODEVIRA_GIT_HOOK_MODE", raising=False)
    monkeypatch.delenv("CODEVIRA_DECISION_LOCK_MODE", raising=False)

    from mcp_server.storage import decisions_store, paths

    paths.ensure_dirs(root)
    (root / ".codevira" / "config.yaml").write_text("schema_version: 1\n")
    decisions_store.invalidate_merged_cache()
    decisions_store.record(
        "The rate stays at 1.",
        context="Agreed with finance.",
        file_path="src/naïve.py",
        do_not_revert=True,
    )
    return root


def test_locked_non_ascii_file_blocks_the_commit(repo: Path) -> None:
    (repo / "src" / "naïve.py").write_text("RATE = 2\n", encoding="utf-8")
    _git(repo, "add", "src")

    assert git_hooks.staged_files(repo)[0] == ["src/naïve.py"]
    assert git_hooks.handle(repo) == 1


def test_commit_range_lists_raw_names(repo: Path) -> None:
    """The CI path reads a range instead of the index."""
    (repo / "src" / "naïve.py").write_text("RATE = 2\n", encoding="utf-8")
    _git(repo, "add", "src")
    _git(repo, "commit", "-q", "-m", "change")

    assert git_hooks.staged_files(repo, base="HEAD~1", head="HEAD")[0] == [
        "src/naïve.py"
    ]
