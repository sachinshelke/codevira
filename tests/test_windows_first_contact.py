"""First-contact failures on Windows: a new user's first three commands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="exercises the Windows console code page"
)


def test_claude_desktop_path_on_windows(monkeypatch, tmp_path):
    from mcp_server import ide_inject

    monkeypatch.setattr(ide_inject.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))

    assert ide_inject._claude_desktop_config_path() == (
        tmp_path / "Claude" / "claude_desktop_config.json"
    )


@windows_only
def test_cli_survives_cp1252_pipes(tmp_path):
    """IDEs and scripts capture our output through a cp1252 pipe."""
    env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")

    proc = subprocess.run(
        [sys.executable, "-m", "mcp_server", "doctor"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=90,
    )

    out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    assert "UnicodeEncodeError" not in out
    assert "summary:" in out


@pytest.mark.parametrize("python_fallback", [False, True])
def test_printed_mcp_snippet_is_valid_json(python_fallback):
    from mcp_server.cli import _mcp_config_snippet

    exe = r"C:\a b\codevira.exe"
    python = r"C:\a b\python.exe"
    project = r"C:\new\test project"
    snippet = _mcp_config_snippet(python if python_fallback else exe, python, project)

    entry = json.loads(snippet)["mcpServers"]["codevira"]
    if python_fallback:
        assert entry["command"] == python
        assert entry["args"] == ["-m", "mcp_server", "--project-dir", project]
    else:
        assert entry["command"] == exe
        assert entry["args"] == ["--project-dir", project]
