"""`codevira init --dry-run` must not write anything.

The CLI runs the legacy `cli.cmd_init()` bootstrap before the v2.2 scaffold,
and only the scaffold was told about `--dry-run`. So a "dry run" created the
global data dir, built the code index, wrote `.codevira/roadmap.yaml` and
`.agents/` into the project, and injected MCP entries into every detected
editor's config (Claude Code, Claude Desktop, Antigravity) — then printed
"[dry-run] No changes made."

Runs the real `python -m mcp_server` entry point with HOME, USERPROFILE,
APPDATA and LOCALAPPDATA pointed at a scratch dir, so a regression writes
there instead of into the developer's editor configs.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _files_under(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


@pytest.fixture
def sandbox(tmp_path):
    home = tmp_path / "home"
    for sub in (
        "",
        "AppData/Roaming",
        "AppData/Local",
        ".claude",
        ".gemini/antigravity",
    ):
        (home / sub).mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "package.json").write_text('{"name": "proj"}\n', encoding="utf-8")
    (repo / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "CODEVIRA_HOME": str(tmp_path / "cv-global"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    env.pop("CODEVIRA_PROJECT_DIR", None)
    return repo, home, tmp_path / "cv-global", env


def test_init_dry_run_writes_nothing(sandbox):
    repo, home, cv_global, env = sandbox
    project_before = _files_under(repo)
    home_before = _files_under(home)

    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "mcp_server",
            "--project-dir",
            str(repo),
            "init",
            "-y",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(repo),
        timeout=120,
    )

    assert r.returncode == 0, r.stdout + r.stderr
    assert _files_under(repo) == project_before, "dry run wrote into the project"
    assert _files_under(home) == home_before, "dry run wrote editor configs"
    assert _files_under(cv_global / "projects") == [], (
        "dry run created global project state"
    )
    assert "dry-run" in r.stdout.lower()
