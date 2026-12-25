r"""Where Claude Desktop's config lives on Windows.

The classic installer reads ``%APPDATA%\Claude``. The Microsoft Store (MSIX)
build has used ``%LOCALAPPDATA%\Claude-Data\<package family>`` and, before
that, the package's private ``LocalCache``. Writing the wrong one leaves the
app with no codevira server and no error.
"""

from __future__ import annotations

import os

import pytest

from mcp_server import ide_inject
from tests._real_home_guard import _config_files

CONFIG = "claude_desktop_config.json"


@pytest.fixture()
def dirs(monkeypatch, tmp_path):
    roaming, local = tmp_path / "Roaming", tmp_path / "Local"
    monkeypatch.setattr(ide_inject.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    return roaming, local


def _write(path, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def _package_dir(local):
    return (
        local
        / "Packages"
        / "Claude_pzs8sxrjxfjjc"
        / "LocalCache"
        / "Roaming"
        / "Claude"
    )


@pytest.mark.parametrize(
    "family", ["claude_pzs8sxrjxfjjc", "AnthropicPBC.Claude_fnn82j28hfe8t"]
)
def test_store_config_in_claude_data_wins(dirs, family):
    roaming, local = dirs
    (roaming / "Claude").mkdir(parents=True)
    _package_dir(local).mkdir(parents=True)
    store = _write(local / "Claude-Data" / family / CONFIG)

    assert ide_inject._claude_desktop_config_path() == store


def test_newest_store_config_when_several(dirs):
    _, local = dirs
    _write(local / "Claude-Data" / "claude_zzz" / CONFIG, mtime=1_000_000)
    newest = _write(local / "Claude-Data" / "claude_aaa" / CONFIG, mtime=2_000_000)

    assert ide_inject._claude_desktop_config_path() == newest


def test_older_store_build_uses_package_folder(dirs):
    _, local = dirs
    _package_dir(local).mkdir(parents=True)

    assert ide_inject._claude_desktop_config_path() == _package_dir(local) / CONFIG


def test_existing_classic_config_beats_a_folder_without_one(dirs):
    roaming, local = dirs
    classic = _write(roaming / "Claude" / CONFIG)
    _package_dir(local).mkdir(parents=True)
    (local / "Claude-Data" / "claude_pzs8sxrjxfjjc").mkdir(parents=True)

    assert ide_inject._claude_desktop_config_path() == classic


def test_store_folder_without_any_config_gets_the_new_one(dirs):
    _, local = dirs
    folder = local / "Claude-Data" / "claude_pzs8sxrjxfjjc"
    folder.mkdir(parents=True)

    assert ide_inject._claude_desktop_config_path() == folder / CONFIG


def test_leak_guard_watches_the_store_configs(tmp_path):
    local = tmp_path / "AppData" / "Local"
    store = _write(local / "Claude-Data" / "claude_pzs8sxrjxfjjc" / CONFIG)
    older = _write(_package_dir(local) / CONFIG)

    assert {store, older} <= set(_config_files(tmp_path))


# ── both builds' configs on one machine ─────────────────────────────────────
# A machine that moved from the classic installer to the Store build (or has
# both) holds two configs, and only the installed build's is read. Writing one
# and guessing wrong left Claude Desktop with no codevira server; every write
# and removal now reaches each existing config.


def _both(dirs):
    roaming, local = dirs
    store = _write(local / "Claude-Data" / "claude_pzs8sxrjxfjjc" / CONFIG)
    classic = _write(roaming / "Claude" / CONFIG)
    return store, classic


def _servers(path):
    import json

    return json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})


def test_write_targets_lists_every_existing_config_store_first(dirs):
    store, classic = _both(dirs)

    assert ide_inject._claude_desktop_write_targets() == [store, classic]


def test_one_config_means_one_target(dirs):
    roaming, _ = dirs
    classic = _write(roaming / "Claude" / CONFIG)

    assert ide_inject._claude_desktop_write_targets() == [classic]


def test_per_project_setup_reaches_both_configs(dirs, tmp_path):
    store, classic = _both(dirs)
    project = tmp_path / "proj"
    project.mkdir()

    ide_inject._inject_claude_desktop(project, "codevira", "python")

    assert _servers(store) and _servers(store) == _servers(classic)


def test_global_setup_reaches_both_configs(dirs):
    store, classic = _both(dirs)

    ide_inject.inject_global_claude_desktop("codevira", "python")

    assert "codevira" in _servers(store) and "codevira" in _servers(classic)


def test_daemon_setup_has_a_surface_per_config(dirs, tmp_path):
    from mcp_server import setup_daemon

    store, classic = _both(dirs)
    ctx = setup_daemon.Ctx.__new__(setup_daemon.Ctx)  # surfaces only read paths here

    paths = [s.path for s in setup_daemon._desktop_surfaces(str(tmp_path), ctx)]

    assert paths == [store, classic]


def test_a_redirected_config_path_is_the_only_target(dirs, tmp_path, monkeypatch):
    """Callers (and tests) that point the config elsewhere must not also have
    the standard configs written behind their back."""
    _both(dirs)
    elsewhere = tmp_path / "elsewhere" / CONFIG
    monkeypatch.setattr(ide_inject, "_claude_desktop_config_path", lambda: elsewhere)

    assert ide_inject._claude_desktop_write_targets() == [elsewhere]
