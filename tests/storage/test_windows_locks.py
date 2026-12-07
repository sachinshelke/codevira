"""OS file locks and atomic saves: dead holders, open files, two processes."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mcp_server.storage import atomic, oslock

REPO = Path(__file__).resolve().parents[2]
windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows refuses to replace an open file"
)

HOLD = """
import sys, time
from pathlib import Path
from mcp_server.storage import atomic
with atomic.file_lock(Path(sys.argv[1])):
    print("locked", flush=True)
    time.sleep(60)
"""

INCREMENT = """
import sys
from pathlib import Path
from mcp_server.storage import atomic
counter = Path(sys.argv[1])
for _ in range(25):
    with atomic.file_lock(counter):
        value = int(counter.read_text(encoding="utf-8") or "0")
        atomic.atomic_write_text(counter, str(value + 1))
"""


def _spawn(code: str, target: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code, str(target)],
        cwd=REPO,
        stdout=subprocess.PIPE,
    )


def test_killed_holder_does_not_block_the_next_writer(tmp_path):
    target = tmp_path / "decisions.jsonl"
    holder = _spawn(HOLD, target)
    assert holder.stdout.readline().strip() == b"locked"
    holder.kill()
    holder.wait()

    started = time.perf_counter()
    with atomic.file_lock(target):
        pass

    assert time.perf_counter() - started < 0.5


def test_a_live_holder_really_excludes_us(tmp_path):
    target = tmp_path / "decisions.jsonl"
    holder = _spawn(HOLD, target)
    try:
        assert holder.stdout.readline().strip() == b"locked"
        entered = threading.Event()

        def take():
            with atomic.file_lock(target):
                entered.set()

        waiter = threading.Thread(target=take, daemon=True)
        waiter.start()
        assert not entered.wait(0.5), "second writer got in while locked"
        holder.kill()
        assert entered.wait(5)
        waiter.join(5)
    finally:
        holder.kill()
        holder.wait()


def test_two_processes_lose_no_updates(tmp_path):
    counter = tmp_path / "counter.txt"
    counter.write_text("0", encoding="utf-8")

    workers = [_spawn(INCREMENT, counter) for _ in range(2)]

    assert [w.wait(60) for w in workers] == [0, 0]
    assert counter.read_text(encoding="utf-8") == "50"


def test_locked_file_can_replace_itself(tmp_path):
    target = tmp_path / "working.jsonl"
    target.write_text("old\n", encoding="utf-8")

    with atomic.file_lock(target):
        atomic.atomic_write_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "new\n"


def test_lock_files_stay_out_of_committed_memory(tmp_path):
    store = tmp_path / "proj" / ".codevira"
    store.mkdir(parents=True)

    with atomic.file_lock(store / "decisions.jsonl"):
        pass

    assert sorted(p.name for p in store.iterdir()) == ["decisions.jsonl"]


def test_existing_lock_path_is_locked_directly(tmp_path):
    lock = tmp_path / "manifest.yaml.lock"

    assert oslock.lock_path_for(lock) == lock


@windows_only
def test_replace_waits_for_a_reader_to_close(tmp_path):
    target = tmp_path / "config.json"
    target.write_text("v1", encoding="utf-8")
    reader = open(target, "rb")  # noqa: SIM115 — closed by the timer
    timer = threading.Timer(0.4, reader.close)
    timer.start()
    try:
        atomic.atomic_write_text(target, "v2")
    finally:
        timer.join()
        reader.close()

    assert target.read_text(encoding="utf-8") == "v2"


@windows_only
def test_replace_that_never_succeeds_keeps_the_original(tmp_path):
    target = tmp_path / "config.json"
    target.write_text("v1", encoding="utf-8")
    source = tmp_path / "new.tmp"
    source.write_text("v2", encoding="utf-8")

    with open(target, "rb"):
        with pytest.raises(PermissionError, match="config.json"):
            atomic.replace_with_retry(source, target, timeout=0.3)
        with pytest.raises(PermissionError):
            atomic.atomic_write_text(target, "v3")

    assert target.read_text(encoding="utf-8") == "v1"
    assert sorted(os.listdir(tmp_path)) == ["config.json", "new.tmp"]


def test_index_lock_excludes_a_second_process(tmp_path, monkeypatch):
    from indexer import index_codebase

    monkeypatch.setattr(index_codebase, "_cache_dir", lambda: tmp_path)
    first = index_codebase._open_index_lock()
    second = index_codebase._open_index_lock()
    assert first is not None and second is not None
    try:
        assert index_codebase._take_index_lock(first, timeout=0)
        assert not index_codebase._take_index_lock(second, timeout=0.2)
    finally:
        os.close(first)
        assert index_codebase._take_index_lock(second, timeout=1)
        os.close(second)
