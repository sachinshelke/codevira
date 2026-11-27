"""A process whose installed code was replaced under it must not mix versions.

Seen 2026-11-28: after an in-place install, a running 4.2.0 server's watcher
lazily imported the 4.3.0 graph generator and crashed on a method its
already-loaded SQLiteGraph lacked. A mixed-version WRITE would be worse.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from mcp_server import _code_identity as ci


@pytest.fixture
def fake_pkg(tmp_path, monkeypatch):
    f = tmp_path / "__init__.py"
    f.write_text('__version__ = "4.3.0"\n')
    monkeypatch.setenv(ci.VERSION_FILE_ENV, str(f))
    monkeypatch.setattr(ci, "STARTUP_SIGNATURE", ci.signature())
    return f


def test_untouched_package_is_not_replaced(fake_pkg):
    assert ci.replaced() is False


def test_a_new_version_on_disk_is_replaced(fake_pkg):
    fake_pkg.write_text('__version__ = "4.4.0"\n')
    assert ci.replaced() is True
    assert ci.version_of(ci.signature()) == "4.4.0"


def test_a_reinstall_of_the_same_version_is_replaced_too(fake_pkg):
    time.sleep(0.01)
    tmp = fake_pkg.with_suffix(".new")
    tmp.write_text('__version__ = "4.3.0"\n')
    os.replace(tmp, fake_pkg)  # what pip does: a new file, same version
    assert ci.replaced() is True


def test_unreadable_package_is_not_treated_as_replaced(fake_pkg):
    fake_pkg.unlink()
    assert ci.replaced() is False


def test_tool_call_is_refused_and_nothing_is_written(monkeypatch, tmp_path):
    """The gate runs before dispatch: the store must not be touched."""
    import asyncio

    import mcp_server.server as srv

    monkeypatch.setattr(ci, "replaced", lambda: True)
    called = []
    monkeypatch.setattr(
        "mcp_server.opt_in.project_folder_gate",
        lambda name: called.append(name),
    )
    out = asyncio.run(srv.call_tool("record_decision", {"decision": "x"}))
    body = json.loads(out[0].text)
    assert body["error"] == "codevira_upgraded" and body["recorded"] is False
    assert called == [], "nothing after the gate may run"


def test_watcher_skips_reindex_after_an_upgrade(monkeypatch):
    from indexer import index_codebase as ic

    monkeypatch.setattr(ci, "replaced", lambda: True)
    ran = []
    monkeypatch.setattr(ic, "_locked_incremental", lambda *a, **k: ran.append(1))
    co = ic.ReindexCoalescer.__new__(ic.ReindexCoalescer)
    co._quiet = True
    assert co._reindex() is None
    assert ran == []
