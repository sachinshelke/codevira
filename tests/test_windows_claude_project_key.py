"""Claude Code finds a project's MCP servers only under its own key spelling.

Claude Code keys ``~/.claude.json`` ``projects`` by its working directory with
forward slashes on Windows (``C:/DEVLOP/app``). Measured with Claude Code
2.1.319: an entry under ``C:\\DEVLOP\\app`` is never read (``claude mcp list``
in that folder reports no servers), the same entry under ``C:/DEVLOP/app``
connects. codevira wrote the backslash spelling, so on Windows the server it
registered never loaded in Claude Code.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from mcp_server import ide_inject as ide
from mcp_server import register_all as ra
from mcp_server import setup_daemon as sd

windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="the key spelling differs only on Windows"
)

CMD = r"C:\Users\me\.local\bin\codevira.exe"


@pytest.fixture
def claude_json(tmp_path, monkeypatch) -> Path:
    cfg = tmp_path / ".claude.json"
    monkeypatch.setattr(ide, "_claude_global_config_path", lambda: cfg)
    monkeypatch.setattr(ide, "_claude_cli_path", lambda: None)
    return cfg


@windows_only
def test_key_uses_forward_slashes_on_windows():
    assert (
        ide.claude_project_key(r"C:\DEVLOP\codevira-demo") == "C:/DEVLOP/codevira-demo"
    )


def test_key_leaves_posix_paths_alone():
    assert ide.claude_project_key("/p/LH") == "/p/LH"


@windows_only
def test_scoped_writer_uses_the_key_claude_code_reads(tmp_path, claude_json):
    project = tmp_path / "demo"
    project.mkdir()
    ide.inject_scoped_claude_code(project, CMD, sys.executable)

    projects = json.loads(claude_json.read_text(encoding="utf-8"))["projects"]
    assert list(projects) == [str(project).replace("\\", "/")]
    entry = projects[str(project).replace("\\", "/")]["mcpServers"]["codevira-demo"]
    assert entry["args"] == ["--project-dir", str(project)]


@windows_only
def test_scoped_writer_moves_an_entry_claude_code_cannot_see(tmp_path, claude_json):
    project = tmp_path / "demo"
    project.mkdir()
    claude_json.write_text(
        json.dumps(
            {
                "projects": {
                    str(project): {
                        "hasTrustDialogAccepted": True,
                        "mcpServers": {
                            "codevira-demo": {"command": "old", "args": []},
                            "other-server": {"command": "keep"},
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    ide.inject_scoped_claude_code(project, CMD, sys.executable)

    projects = json.loads(claude_json.read_text(encoding="utf-8"))["projects"]
    old = projects[str(project)]
    # the user's own server and settings stay where Claude Code put them
    assert old["mcpServers"] == {"other-server": {"command": "keep"}}
    assert old["hasTrustDialogAccepted"] is True
    # and codevira now lives under the key Claude Code reads
    new = projects[str(project).replace("\\", "/")]["mcpServers"]
    assert list(new) == ["codevira-demo"] and new["codevira-demo"]["command"] == CMD


@windows_only
def test_register_all_uses_the_key_claude_code_reads(tmp_path):
    cfg = tmp_path / "cc.json"
    cfg.write_text("{}", encoding="utf-8")
    ra._rewrite_surface(
        cfg,
        [r"C:\p\LH"],
        CMD,
        sys.executable,
        "claude_code",
        scope=ra.SCOPE_PER_PROJECT,
        dry_run=False,
    )
    assert list(json.loads(cfg.read_text(encoding="utf-8"))["projects"]) == ["C:/p/LH"]


@windows_only
def test_daemon_switch_uses_the_key_claude_code_reads(tmp_path, claude_json):
    project = tmp_path / "demo"
    project.mkdir()
    claude_json.write_text(
        json.dumps(
            {
                "projects": {
                    str(project): {"mcpServers": {"codevira-demo": {"args": []}}}
                }
            }
        ),
        encoding="utf-8",
    )
    ctx = sd.Ctx(url="http://127.0.0.1:1/mcp", token="t", cmd_path=CMD, python_exe=CMD)
    surface = sd._claude_surfaces(str(project), ctx)[0]
    data = json.loads(claude_json.read_text(encoding="utf-8"))
    surface.apply(data)

    new = data["projects"][str(project).replace("\\", "/")]["mcpServers"]
    # the existing entry name is kept, so allow-lists keep matching
    assert list(new) == ["codevira-demo"] and new["codevira-demo"]["type"] == "http"
