"""Keeping the daemon alive on Windows.

macOS's launchd restarts a crashed daemon. Windows' Task Scheduler only starts
programs, so the logon task runs ``codevira daemon supervise``, which restarts
the daemon when it exits for any reason except a requested stop.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcp_server import daemon_supervisor as sup


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Throw-away CODEVIRA_HOME for this process and any process it starts."""
    from mcp_server import _procs
    from mcp_server import daemon_lifecycle as lc
    from mcp_server import paths as paths_mod

    home = tmp_path / "cv home"
    home.mkdir()
    monkeypatch.setenv("CODEVIRA_HOME", str(home))
    monkeypatch.setenv("CODEVIRA_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr(paths_mod, "get_global_home", lambda: home)
    monkeypatch.delenv(sup.SUPERVISED_ENV, raising=False)
    yield home
    info = lc.read_info()
    if info is not None:
        _procs.terminate(info["pid"], force=True)
    lc._children.clear()


class _Launcher:
    """Fake daemon starts: each run returns the next exit code."""

    def __init__(self, codes, *, on_exit=None):
        self.codes = list(codes)
        self.runs = 0
        self.on_exit = on_exit or {}

    def __call__(self, port):
        self.runs += 1
        run = self.runs

        def wait():
            action = self.on_exit.get(run)
            if action:
                action()
            return self.codes.pop(0)

        return wait


def _supervise(launcher, **kw):
    sleeps = []
    os.environ.pop(sup.SUPERVISED_ENV, None)
    kw.setdefault("delay", 7.0)
    try:
        code = sup.supervise(0, launch=launcher, sleep=sleeps.append, **kw)
    finally:
        os.environ.pop(sup.SUPERVISED_ENV, None)  # supervise() sets it in-process
    return code, sleeps


def test_a_crashed_daemon_is_started_again(home):
    launcher = _Launcher([1, 0], on_exit={2: sup.request_stop})

    code, sleeps = _supervise(launcher)

    assert code == 0 and launcher.runs == 2
    assert sleeps == [7.0]  # waited once, after the crash


def test_a_requested_stop_ends_supervision(home):
    launcher = _Launcher([0], on_exit={1: sup.request_stop})

    code, _ = _supervise(launcher)

    assert code == 0 and launcher.runs == 1
    assert not sup.stop_marker_path().exists()  # consumed


def test_an_upgrade_exit_restarts_at_once(home):
    launcher = _Launcher([sup.EXIT_RESTART, 0], on_exit={2: sup.request_stop})

    code, sleeps = _supervise(launcher)

    assert code == 0 and launcher.runs == 2
    assert sleeps == []


def test_a_daemon_that_keeps_crashing_is_given_up_on(home):
    launcher = _Launcher([1] * 50)

    code, _ = _supervise(launcher, max_exits=4)

    assert code == 1 and launcher.runs == 4
    assert "giving up" in sup.log_path().read_text(encoding="utf-8")


def test_a_stale_stop_marker_does_not_stop_a_new_supervisor(home):
    sup.request_stop()  # left by a `daemon stop` with nothing supervising
    launcher = _Launcher([0], on_exit={1: sup.request_stop})

    code, _ = _supervise(launcher)

    assert code == 0 and launcher.runs == 1


def test_supervisor_pid_is_known_only_while_it_runs(home):
    seen = []
    launcher = _Launcher(
        [0],
        on_exit={1: lambda: (seen.append(sup.supervisor_pid()), sup.request_stop())},
    )

    _supervise(launcher)

    assert seen == [os.getpid()]
    assert sup.supervisor_pid() is None


def test_the_logon_task_runs_the_supervisor():
    from mcp_server.daemon_service import build_task_xml

    assert "daemon supervise --port 7117" in build_task_xml(7117)


# ── real processes ─────────────────────────────────────────────────────────


def _python(env):
    from mcp_server import _procs

    return _procs.python_executable(env)


def _wait(predicate, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    return None


def _start_supervisor(home):
    repo = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(repo), env.get("PYTHONPATH", "")) if p
    )
    env["CODEVIRA_NO_UPDATE_CHECK"] = "1"
    return subprocess.Popen(
        [
            _python(env),
            "-m",
            "mcp_server",
            "daemon",
            "supervise",
            "--port",
            "0",
            "--delay",
            "1",
        ],
        env=env,
        cwd=str(home),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="launchd supervises on macOS")
def test_restart_keeps_the_daemon_supervised(home):
    from mcp_server import daemon_lifecycle as lc

    supervisor = _start_supervisor(home)
    try:
        first = _wait(lambda: sup.supervisor_pid() and lc.find_running())
        assert first, "the supervisor never started a daemon"

        again = lc.restart(timeout=30)

        assert again["action"] == "restarted" and again["pid"] != first["pid"]
        assert supervisor.poll() is None, "restart ended supervision"
        assert lc.stop(timeout=30)["stopped"] is True
        assert supervisor.wait(timeout=30) == 0
    finally:
        if supervisor.poll() is None:
            supervisor.kill()


@pytest.mark.skipif(sys.platform != "win32", reason="launchd supervises on macOS")
def test_supervisor_restarts_a_killed_daemon_and_stops_on_request(home):
    from mcp_server import _procs
    from mcp_server import daemon_lifecycle as lc

    supervisor = _start_supervisor(home)
    try:
        first = _wait(lc.find_running)
        assert first, "the supervisor never started a daemon"

        _procs.terminate(first["pid"], force=True)  # a crash, as far as it knows
        second = _wait(
            lambda: (r := lc.find_running()) and r["pid"] != first["pid"] and r
        )
        assert second, (
            "the killed daemon was not started again:\n"
            + sup.log_path().read_text(encoding="utf-8", errors="replace")
        )

        assert lc.stop(timeout=30)["stopped"] is True
        assert supervisor.wait(timeout=30) == 0
        assert lc.find_running() is None
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
        run = lc.read_info()
        if run:
            _procs.terminate(run["pid"], force=True)


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX re-execs in place")
def test_a_supervised_daemon_leaves_an_upgrade_restart_to_the_supervisor(tmp_path):
    from test_daemon import _start_daemon

    vfile = tmp_path / "version.py"
    vfile.write_text('__version__ = "1.0.0"\n')
    (tmp_path / "d").mkdir()
    d = _start_daemon(
        tmp_path / "d",
        env_extra={
            "CODEVIRA_DAEMON_VERSION_FILE": str(vfile),
            "CODEVIRA_DAEMON_UPGRADE_CHECK_S": "0.2",
            sup.SUPERVISED_ENV: "1",
        },
    )
    try:
        time.sleep(1.0)
        vfile.write_text('__version__ = "1.0.1"\n')
        assert d.proc.wait(timeout=30) == sup.EXIT_RESTART
        time.sleep(2.0)  # a self-started replacement would have written it by now
        assert not (d.home / "daemon" / "daemon.json").exists()
    finally:
        if d.proc.poll() is None:
            d.proc.kill()
