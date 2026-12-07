"""Asking about, starting and stopping processes, on every platform.

On Windows ``os.kill(pid, 0)`` is not a liveness probe (0 is CTRL_C_EVENT),
there is no ``ps`` and no SIGKILL, and a virtual environment's ``python.exe``
is a launcher whose pid is not the interpreter's.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from mcp_server import _procs

REPO = Path(__file__).resolve().parent.parent
SLEEP = "import time; time.sleep(60)"


@pytest.fixture
def child():
    env = dict(os.environ)
    proc = subprocess.Popen(
        [_procs.python_executable(env), "-c", SLEEP, "codevira-marker-7f3a"], env=env
    )
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def test_pid_alive_follows_the_process(child):
    assert _procs.pid_alive(child.pid) is True

    child.kill()
    child.wait()

    assert _procs.pid_alive(child.pid) is False


def test_pid_alive_of_ourselves_and_of_nothing():
    assert _procs.pid_alive(os.getpid()) is True
    assert _procs.pid_alive(0) is False
    assert _procs.pid_alive(-1) is False


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX probes with signal 0")
def test_pid_alive_never_signals_on_windows(child, monkeypatch):
    def _no_signals(*args):
        raise AssertionError(f"os.kill{args} would send CTRL_C_EVENT")

    monkeypatch.setattr(os, "kill", _no_signals)

    assert _procs.pid_alive(child.pid) is True


def test_command_line_shows_the_arguments(child):
    assert "codevira-marker-7f3a" in _procs.command_line(child.pid)


def test_command_line_of_a_dead_process_is_empty(child):
    child.kill()
    child.wait()

    assert _procs.command_line(child.pid) == ""


@pytest.mark.parametrize("force", [False, True])
def test_terminate_ends_the_process(child, force):
    _procs.terminate(child.pid, force=force)

    child.wait(timeout=10)
    assert _procs.pid_alive(child.pid) is False


def test_terminate_of_a_dead_process_is_not_an_error(child):
    child.kill()
    child.wait()

    _procs.terminate(child.pid)
    _procs.terminate(child.pid, force=True)


def test_child_pid_is_the_interpreter_pid_and_keeps_the_environment():
    """``daemon start`` recognises its daemon by this pid."""
    env = dict(os.environ)
    proc = subprocess.Popen(
        [
            _procs.python_executable(env),
            "-c",
            "import os, sys; print(os.getpid()); print(sys.prefix)",
        ],
        env=env,
        stdout=subprocess.PIPE,
        encoding="utf-8",
    )
    out, _ = proc.communicate(timeout=60)
    pid, prefix = out.splitlines()

    assert int(pid) == proc.pid
    assert Path(prefix) == Path(sys.prefix)


def test_detached_child_outlives_its_parent(tmp_path):
    marker = tmp_path / "grandchild-finished.txt"
    parent = textwrap.dedent(
        """
        import os, subprocess, sys
        from mcp_server import _procs
        grandchild = (
            "import sys, time, pathlib; time.sleep(2); "
            "pathlib.Path(sys.argv[1]).write_text('ok', encoding='utf-8')"
        )
        env = dict(os.environ)
        subprocess.Popen(
            [_procs.python_executable(env), "-c", grandchild, sys.argv[1]],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_procs.detached_popen_kwargs(),
        )
        """
    )
    subprocess.run(
        [sys.executable, "-c", parent, str(marker)],
        env={**os.environ, "PYTHONPATH": str(REPO)},
        check=True,
        timeout=60,
    )
    assert not marker.exists(), "the parent waited for the child"

    deadline = time.monotonic() + 30
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)

    assert marker.read_text(encoding="utf-8") == "ok"


def test_daemon_stop_path_works_without_sigkill(child):
    from mcp_server import daemon_lifecycle as lc

    lc._signal_and_wait(child.pid, timeout=10)

    child.wait(timeout=10)


def test_daemon_process_is_recognised_by_its_command_line():
    from mcp_server import daemon_lifecycle as lc

    env = dict(os.environ)
    proc = subprocess.Popen(
        [_procs.python_executable(env), "-c", SLEEP, "mcp_server", "daemon", "run"],
        env=env,
    )
    try:
        assert lc._is_daemon_process(proc.pid) is True
        assert lc._is_daemon_process(os.getpid()) is False
    finally:
        proc.kill()
        proc.wait()
