"""``~/.claude/settings.json`` as Windows editors save it.

Windows PowerShell 5.1 and some editors put a byte-order mark in front of
UTF-8, and older ones write the ANSI code page.
"""

from __future__ import annotations

import codecs
import json
from pathlib import Path

import pytest

from mcp_server import claude_hook_entries, ide_inject, setup_wizard
from mcp_server.cli_uninstall import _remove_claude_hook_entries

_OURS = {
    "type": "command",
    "command": "codevira.exe",
    "args": ["engine", "hook", "Stop"],
}
_SETTINGS = {"model": "opus", "hooks": {"Stop": [{"hooks": [_OURS]}]}}


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    return path


def _write_with_bom(path: Path) -> None:
    path.write_bytes(codecs.BOM_UTF8 + json.dumps(_SETTINGS).encode("utf-8"))


def _register():
    step = setup_wizard._plan_hook_steps()[-1]
    return setup_wizard._install_hook_registrations(step, dry_run=False)


def test_our_hooks_are_found_behind_a_bom(settings: Path) -> None:
    _write_with_bom(settings)
    assert claude_hook_entries.codevira_hooks_in(settings) == [_OURS]


def test_setup_registers_into_a_file_with_a_bom(settings: Path) -> None:
    _write_with_bom(settings)
    result = _register()
    assert result.succeeded, result.error
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["model"] == "opus"
    assert "PreToolUse" in data["hooks"]


def test_uninstall_edits_a_file_with_a_bom(settings: Path) -> None:
    _write_with_bom(settings)
    assert _remove_claude_hook_entries(settings)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data == {"model": "opus"} or data == {"model": "opus", "hooks": {}}


def test_setup_reports_an_ansi_file_and_leaves_it_alone(settings: Path) -> None:
    raw = '{"env": {"NAME": "José"}}'.encode("cp1252")
    settings.write_bytes(raw)
    result = _register()
    assert not result.succeeded
    assert "UTF-8" in (result.error or "")
    assert settings.read_bytes() == raw


def test_editor_config_with_a_bom_is_merged_not_refused(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    path.write_bytes(codecs.BOM_UTF8 + b'{"mcpServers": {"other": {"command": "x"}}}')
    assert ide_inject._is_valid_json(path)
    data = ide_inject._read_json_safe(path)
    data["mcpServers"]["codevira"] = {"command": "codevira"}
    ide_inject._write_json_safe(path, data)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert set(written["mcpServers"]) == {"other", "codevira"}


def test_editor_config_in_the_ansi_code_page_is_never_overwritten(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mcp.json"
    raw = '{"mcpServers": {"other": {"command": "Jos\u00e9"}}}'.encode("cp1252")
    path.write_bytes(raw)
    data = ide_inject._read_json_safe(path)
    data.setdefault("mcpServers", {})["codevira"] = {"command": "codevira"}
    with pytest.raises(ide_inject.ConfigUnreadableError):
        ide_inject._write_json_safe(path, data)
    assert path.read_bytes() == raw


# ── UTF-16 (Windows PowerShell 5.1 `>`, Notepad "Unicode") ─────────────────
# It decodes without loss, and the editors themselves read UTF-8, so codevira
# reads it and writes it back as UTF-8 rather than refusing it.


def _write_utf16(path: Path, data: dict) -> None:
    path.write_bytes(codecs.BOM_UTF16_LE + json.dumps(data).encode("utf-16-le"))


def _utf8_json(path: Path) -> dict:
    raw = path.read_bytes()
    assert not raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    return json.loads(raw.decode("utf-8"))


def test_decode_config_bytes_reads_every_bom() -> None:
    from mcp_server._textenc import decode_config_bytes

    text = '{"name": "Jos\u00e9"}'
    for raw in (
        text.encode("utf-8"),
        codecs.BOM_UTF8 + text.encode("utf-8"),
        codecs.BOM_UTF16_LE + text.encode("utf-16-le"),
        codecs.BOM_UTF16_BE + text.encode("utf-16-be"),
    ):
        assert decode_config_bytes(raw) == text
    with pytest.raises(UnicodeDecodeError):
        decode_config_bytes(text.encode("cp1252"))


def test_our_hooks_are_found_in_a_utf16_file(settings: Path) -> None:
    _write_utf16(settings, _SETTINGS)
    assert claude_hook_entries.codevira_hooks_in(settings) == [_OURS]


def test_setup_registers_into_a_utf16_file_and_saves_utf8(settings: Path) -> None:
    _write_utf16(settings, _SETTINGS)
    result = _register()
    assert result.succeeded, result.error
    data = _utf8_json(settings)
    assert data["model"] == "opus"
    assert "PreToolUse" in data["hooks"]


def test_uninstall_edits_a_utf16_file(settings: Path) -> None:
    _write_utf16(settings, _SETTINGS)
    assert _remove_claude_hook_entries(settings)
    assert _utf8_json(settings) in ({"model": "opus"}, {"model": "opus", "hooks": {}})


def test_editor_config_in_utf16_is_merged_not_refused(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    _write_utf16(path, {"mcpServers": {"other": {"command": "Jos\u00e9"}}})
    assert ide_inject._is_valid_json(path)
    assert ide_inject._config_file_proves_install(path)
    data = ide_inject._read_json_safe(path)
    data["mcpServers"]["codevira"] = {"command": "codevira"}
    ide_inject._write_json_safe(path, data)
    written = _utf8_json(path)
    assert written["mcpServers"]["other"] == {"command": "Jos\u00e9"}
    assert "codevira" in written["mcpServers"]


def test_daemon_setup_reads_a_utf16_config(tmp_path: Path) -> None:
    from mcp_server import setup_daemon

    path = tmp_path / ".claude.json"
    _write_utf16(path, {"projects": {}})
    data, raw = setup_daemon._read_strict(path)
    assert data == {"projects": {}}
    assert raw == path.read_bytes()  # kept byte-exact for the undo manifest
