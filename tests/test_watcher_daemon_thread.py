"""The file watcher must not resolve the project on watchdog's threads.

In the shared daemon the project lives in a per-request ContextVar. Watchdog
delivers events on its own threads, which carry no request, so the handler
used to raise ProjectNotBoundError on every save and live reindexing never ran.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from indexer import index_codebase as ic
from mcp_server import paths


def test_watcher_events_on_an_unbound_thread_reach_the_coalescer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    monkeypatch.setattr(ic, "_load_config", lambda: {"watched_dirs": ["src"]})
    monkeypatch.setattr(paths, "_daemon_mode", True)

    token = paths._request_project.set(proj)
    try:
        observer = ic.start_background_watcher(quiet=True)
    finally:
        paths._request_project.reset(token)
    assert observer is not None

    calls: list[int] = []
    observer.codevira_coalescer.request = lambda: calls.append(1)
    handler = next(iter(next(iter(observer._handlers.values()))))
    errors: list[BaseException] = []

    class _Ev:
        is_directory = False
        src_path = str(proj / "src" / "a.py")

    def fire() -> None:  # a fresh thread: no request context, like watchdog's
        try:
            handler.on_modified(_Ev())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=fire)
    t.start()
    t.join(5)
    ic.stop_background_watcher(observer)
    assert errors == []
    assert calls == [1]
