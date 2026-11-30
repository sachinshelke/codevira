"""A stdio server whose codevira was reinstalled under it exits by itself."""

from __future__ import annotations

import threading

from mcp_server import server


def _start(monkeypatch, replaced: bool):
    exited = threading.Event()
    monkeypatch.setenv(server.STALE_CHECK_ENV, "0.05")
    monkeypatch.setattr(server._code_identity, "replaced", lambda: replaced)
    monkeypatch.setattr("os._exit", lambda code: exited.set())
    return exited, server._start_stale_exit_watch()


def test_replaced_server_exits(monkeypatch):
    exited, stop = _start(monkeypatch, True)
    try:
        assert exited.wait(3)
    finally:
        stop.set()


def test_current_server_keeps_running(monkeypatch):
    exited, stop = _start(monkeypatch, False)
    try:
        assert not exited.wait(0.4)
    finally:
        stop.set()


def test_watch_can_be_disabled(monkeypatch):
    monkeypatch.setenv(server.STALE_CHECK_ENV, "0")
    assert server._start_stale_exit_watch() is None
