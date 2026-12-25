"""Detect a test run that wrote codevira entries into the REAL editor configs.

A past test leaked 12 entries into a developer's real ``~/.claude.json`` and
friends. Patching HOME per test cannot catch a test that forgot to, so the
suite also compares a fingerprint of the real configs before and after the run.

The fingerprint covers only what codevira could have written: every ``codevira*``
MCP entry (top level and per Claude Code project) in each editor config, plus
codevira's own backup dir and client-config manifest. Unrelated churn (Claude
Code rewrites ``~/.claude.json`` all the time while a suite runs) is ignored,
so the guard has no false alarms from a developer using their editor.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def real_home() -> Path:
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        return Path(os.path.expanduser("~"))


def _config_files(home: Path) -> list[Path]:
    local = home / "AppData" / "Local"
    store = [
        *local.glob("Claude-Data/*/claude_desktop_config.json"),
        *local.glob(
            "Packages/*Claude_*/LocalCache/Roaming/Claude/claude_desktop_config.json"
        ),
    ]
    return [
        *sorted(store),
        home / ".claude.json",
        home / ".cursor" / "mcp.json",
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".gemini" / "antigravity" / "mcp_config.json",
        home / ".codeium" / "windsurf" / "mcp_config.json",
        home / ".windsurf" / "mcp_config.json",
        home
        / "Library"
        / "Application Support"
        / "Claude"
        / "claude_desktop_config.json",
        home / ".config" / "Claude" / "claude_desktop_config.json",
        home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json",
    ]


def _codevira_entries(path: Path) -> object:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    maps = []
    if isinstance(data, dict):
        maps.append(("", data.get("mcpServers")))
        projects = data.get("projects")
        if isinstance(projects, dict):
            for k, v in projects.items():
                if isinstance(v, dict):
                    maps.append((k, v.get("mcpServers")))
    out = {}
    for where, m in maps:
        if isinstance(m, dict):
            for key, val in m.items():
                if key == "codevira" or key.startswith("codevira-"):
                    out[f"{where}::{key}"] = val
    return out


def _codex_files(home: Path) -> list[Path]:
    files = [home / ".codex" / "config.toml"]
    alt = os.environ.get("CODEX_HOME")
    if alt:
        files.append(Path(alt) / "config.toml")
    return files


def _codex_entries(path: Path) -> object:
    """Read-only: every ``codevira*`` table of a Codex config.toml."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        from mcp_server.codex_toml import server_entries

        return {
            k: v
            for k, v in server_entries(text).items()
            if k == "codevira" or k.startswith("codevira-")
        }
    except Exception:
        # unparseable: fall back to every line that mentions codevira
        return sorted(ln for ln in text.splitlines() if "codevira" in ln)


def fingerprint(home: Path | None = None) -> str:
    home = home or real_home()
    snap: dict[str, object] = {}
    for f in _config_files(home):
        snap[str(f)] = _codevira_entries(f)
    for f in _codex_files(home):
        snap[str(f)] = _codex_entries(f)
    backups = home / ".codevira" / "backups" / "client-configs"
    snap["backups"] = (
        sorted(p.name for p in backups.iterdir()) if backups.is_dir() else []
    )
    manifest = home / ".codevira" / "daemon" / "client-configs.json"
    snap["manifest"] = manifest.read_text() if manifest.is_file() else None
    return hashlib.sha256(json.dumps(snap, sort_keys=True).encode()).hexdigest()
