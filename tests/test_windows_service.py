"""Stopping the daemon gently, and starting it when the user signs in to Windows.

Nothing here reaches the real Task Scheduler: every ``ServiceCtl`` gets a fake
runner, and the suite points the real one at a program that does not exist.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from argparse import Namespace
from pathlib import Path

import httpx
import pytest

from mcp_server import _procs
from mcp_server import daemon_lifecycle as lc
from mcp_server import daemon_service as svc_mod
from mcp_server import paths as paths_mod
from mcp_server.daemon_service import ServiceCtl

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Throw-away CODEVIRA_HOME for this process and any daemon it starts."""
    h = tmp_path / "cv home é"
    h.mkdir()
    monkeypatch.setenv("CODEVIRA_HOME", str(h))
    monkeypatch.setenv("CODEVIRA_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr(paths_mod, "get_global_home", lambda: h)
    yield h
    info = lc.read_info()
    if info is not None:
        _procs.terminate(info["pid"], force=True)
    for child in list(lc._children.values()):
        child.kill()
        child.wait()
    lc._children.clear()


class FakeSchtasks:
    def __init__(self, registered: bool = False, fail: str | None = None):
        self.registered = registered
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        verb = argv[1].lstrip("/").lower()
        rc = 0
        if verb == self.fail:
            rc = 1
        elif verb == "query":
            rc = 0 if self.registered else 1
        elif verb == "create":
            self.registered = True
        elif verb == "delete":
            self.registered = False
        return subprocess.CompletedProcess(argv, rc, "", "Access is denied." * rc)

    def verbs(self) -> list[str]:
        return [c[1] for c in self.calls]


def _windows_ctl(tmp_path, runner=None) -> ServiceCtl:
    return ServiceCtl(
        plist=tmp_path / "task folder" / "daemon.task.xml",
        runner=runner or FakeSchtasks(),
        platform="win32",
    )


# ── graceful shutdown ───────────────────────────────────────────────────────


def _url(info, path):
    return f"http://127.0.0.1:{info['port']}{path}"


def test_shutdown_needs_the_token(home):
    info = lc.start(port=0, timeout=30)

    reply = httpx.post(_url(info, "/shutdown"), timeout=5)

    assert reply.status_code == 401
    time.sleep(0.5)
    assert lc.find_running() is not None


def test_shutdown_with_the_token_exits_cleanly(home):
    info = lc.start(port=0, timeout=30)
    daemon = lc._children[info["pid"]]

    reply = httpx.post(
        _url(info, "/shutdown"),
        headers={"Authorization": f"Bearer {lc.token()}"},
        timeout=5,
    )

    assert reply.status_code == 200
    assert daemon.wait(timeout=30) == 0
    assert not (home / "daemon" / "daemon.json").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX stops with SIGTERM")
def test_stop_asks_before_it_kills(home, monkeypatch):
    info = lc.start(port=0, timeout=30)
    daemon = lc._children[info["pid"]]

    def _no_killing(pid, *, force=False):
        raise AssertionError("the daemon was killed instead of asked to stop")

    with monkeypatch.context() as patched:  # undone before teardown needs it
        patched.setattr(lc._procs, "terminate", _no_killing)
        result = lc.stop(timeout=30)

    assert result["stopped"] is True and result["pid"] == info["pid"]
    assert daemon.wait(timeout=10) == 0


def _stop_without_killing(monkeypatch, **patches):
    def _no_killing(pid, *, force=False):
        raise AssertionError("the daemon was killed instead of asked to stop")

    with monkeypatch.context() as patched:
        patched.setattr(lc._procs, "terminate", _no_killing)
        for name, value in patches.items():
            patched.setattr(lc, name, value)
        return lc.stop(timeout=30)


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX stops with SIGTERM")
def test_stop_still_asks_when_one_health_check_misses(home, monkeypatch):
    """On a busy machine one /health can outlast its 2 s timeout. That one
    miss used to mean "cannot ask", so the daemon was killed mid-write."""
    info = lc.start(port=0, timeout=30)
    daemon = lc._children[info["pid"]]
    real_probe, calls = lc.probe, []

    def miss_once(port):
        calls.append(port)
        return None if len(calls) == 1 else real_probe(port)

    result = _stop_without_killing(monkeypatch, probe=miss_once)

    assert result["stopped"] is True and result["pid"] == info["pid"]
    assert daemon.wait(timeout=10) == 0


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX stops with SIGTERM")
def test_stop_asks_again_when_the_first_request_fails(home, monkeypatch):
    info = lc.start(port=0, timeout=30)
    daemon = lc._children[info["pid"]]
    real_ask, calls = lc._ask_to_shut_down, []

    def fail_once(port):
        calls.append(port)
        return False if len(calls) == 1 else real_ask(port)

    result = _stop_without_killing(monkeypatch, _ask_to_shut_down=fail_once)

    assert result["stopped"] is True and len(calls) == 2
    assert daemon.wait(timeout=10) == 0


def test_stop_still_works_when_the_request_fails(home, monkeypatch):
    info = lc.start(port=0, timeout=30)
    monkeypatch.setattr(lc, "_ask_to_shut_down", lambda *a, **k: False)

    result = lc.stop(timeout=30)

    assert result["stopped"] is True
    assert lc.pid_alive(info["pid"]) is False


# ── starting at sign-in ─────────────────────────────────────────────────────


def test_install_registers_a_per_user_logon_task(tmp_path, monkeypatch):
    monkeypatch.setenv("USERDOMAIN", "BOX")
    monkeypatch.setenv("USERNAME", "Zoë Smith")
    runner = FakeSchtasks()
    ctl = _windows_ctl(tmp_path, runner)

    definition = ctl.install(7117)

    assert ctl.supported and ctl.installed() and ctl.loaded()
    assert runner.verbs()[:2] == ["/Create", "/Run"]
    create = runner.calls[0]
    assert create[create.index("/XML") + 1] == str(definition)
    task = ET.fromstring(definition.read_bytes().decode("utf-16"))
    trigger = task.find("t:Triggers/t:LogonTrigger/t:UserId", NS)
    principal = task.find("t:Principals/t:Principal", NS)
    assert trigger.text == "BOX\\Zoë Smith"
    assert principal.find("t:UserId", NS).text == "BOX\\Zoë Smith"
    assert principal.find("t:RunLevel", NS).text == "LeastPrivilege"
    assert principal.find("t:LogonType", NS).text == "InteractiveToken"
    command = task.find("t:Actions/t:Exec/t:Command", NS).text
    assert command.startswith('"') and command.endswith('"')
    args = task.find("t:Actions/t:Exec/t:Arguments", NS).text
    assert args == "-m mcp_server daemon supervise --port 7117"
    limit = task.find("t:Settings/t:ExecutionTimeLimit", NS).text
    assert limit == "PT0S"


@pytest.mark.skipif(sys.platform != "win32", reason="pythonw.exe is Windows only")
def test_the_task_opens_no_console_window(tmp_path):
    definition = _windows_ctl(tmp_path).install(7117)

    task = ET.fromstring(definition.read_bytes().decode("utf-16"))
    command = task.find("t:Actions/t:Exec/t:Command", NS).text.strip('"')

    assert Path(command).name.lower() == "pythonw.exe"


def test_uninstall_removes_the_task_and_its_file(tmp_path):
    runner = FakeSchtasks()
    ctl = _windows_ctl(tmp_path, runner)
    definition = ctl.install(7117)

    assert ctl.uninstall() is True

    assert "/Delete" in runner.verbs()
    assert not definition.exists() and runner.registered is False
    assert ctl.uninstall() is False


def test_a_refused_task_is_reported_and_leaves_nothing_behind(tmp_path):
    ctl = _windows_ctl(tmp_path, FakeSchtasks(fail="create"))

    with pytest.raises(svc_mod.ServiceError, match="Access is denied"):
        ctl.install(7117)

    assert ctl.installed() is False


def test_daemon_commands_do_not_go_through_the_logon_task(home, tmp_path):
    """Task Scheduler does not keep the daemon alive, so start and stop manage
    the process themselves. The task itself runs ``daemon start``."""
    runner = FakeSchtasks()
    ctl = _windows_ctl(tmp_path, runner)
    ctl.install(7117)
    runner.calls.clear()

    started = lc.start(port=0, timeout=30, service=ctl)
    stopped = lc.stop(timeout=30, service=ctl)

    assert started["action"] == "started" and stopped["stopped"]
    assert not {"/Run", "/End", "/Delete"} & set(runner.verbs())


def test_uninstalling_the_task_also_stops_the_daemon(home, tmp_path):
    ctl = _windows_ctl(tmp_path)
    ctl.install(7117)
    started = lc.start(port=0, timeout=30, service=ctl)

    assert lc.uninstall(service=ctl) is True

    assert lc.pid_alive(started["pid"]) is False


def test_cli_install_and_status_name_the_logon_task(
    home, tmp_path, monkeypatch, capsys
):
    from mcp_server.cli_daemon import cmd_daemon

    runner = FakeSchtasks()
    ctl = _windows_ctl(tmp_path, runner)
    monkeypatch.setattr(lc, "ServiceCtl", lambda: ctl)

    cmd_daemon(Namespace(daemon_action="status", json=False, timeout=1.0))
    assert "logon task: not installed" in capsys.readouterr().out
    ctl.install(7117)
    cmd_daemon(Namespace(daemon_action="status", json=False, timeout=1.0))
    out = capsys.readouterr().out

    assert "logon task: installed" in out and "launchd" not in out


@pytest.mark.skipif(sys.platform != "win32", reason="pythonw.exe is Windows only")
def test_daemon_start_works_without_a_console(home):
    """What the logon task runs: pythonw has no stdout or stderr."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    repo = Path(__file__).resolve().parent.parent

    done = subprocess.run(
        [
            str(pythonw),
            "-m",
            "mcp_server",
            "daemon",
            "start",
            "--port",
            "0",
            "--timeout",
            "30",
        ],
        cwd=repo,
        timeout=90,
    )

    assert done.returncode == 0
    info = json.loads((home / "daemon" / "daemon.json").read_text(encoding="utf-8"))
    assert _procs.pid_alive(info["pid"])
    # The daemon itself must have a (hidden) console, or every git call it
    # makes would flash a window.
    assert "pythonw" not in _procs.command_line(info["pid"]).lower()


def test_the_suite_cannot_reach_the_real_task_scheduler():
    with pytest.raises(OSError):
        svc_mod.default_runner(["schtasks", "/Query"])
