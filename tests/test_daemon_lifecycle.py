"""Daemon lifecycle: start / stop / status / restart / install, and per-agent sessions.

What this file defends
----------------------
* The commands drive a REAL daemon subprocess (free port, throw-away
  ``CODEVIRA_HOME``): start is idempotent, stop is graceful, restart changes
  the pid and keeps the port, status exit codes are 0 / 3.
* Stale-state safety: a dead pid in daemon.json is cleaned up; a pid that was
  REUSED by an unrelated program is never signalled; a foreign program on the
  port is reported and left alone.
* An upgrade (daemon version != installed version) restarts the daemon on
  ``start``; ``status`` only reports it.
* The token: printed, rotated without a restart (old one dies, new one works),
  a missing token is recreated and a loose one tightened to 0600.
* launchd: the plist's content, install/uninstall through an INJECTED
  ``launchctl`` (nothing here can reach the real launchd: the autouse fixture
  makes the default runner raise), and a clear refusal off macOS.
* ``X-Codevira-Session`` gives each agent its own session id on one project.
"""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import socket
import subprocess
import sys
import textwrap
import time
from argparse import Namespace
from pathlib import Path

import httpx
import pytest

from mcp_server import _procs
from mcp_server import daemon_lifecycle as lc
from mcp_server import daemon_service as svc_mod

from mcp_server import paths as paths_mod
from mcp_server.daemon_service import ServiceCtl

# The file's `home` fixture patches default_plist_path; keep the real one.
_REAL_DEFAULT_PLIST_PATH = svc_mod.default_plist_path

REPO = Path(__file__).resolve().parent.parent


# ── fixtures ────────────────────────────────────────────────────────────────


def _no_real_launchctl(argv):  # pragma: no cover - only runs if a test leaks
    raise AssertionError(f"a test reached the REAL launchctl: {argv}")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Throw-away CODEVIRA_HOME for this process AND any daemon it spawns."""
    h = tmp_path / "cv-home"
    h.mkdir()
    monkeypatch.setenv("CODEVIRA_HOME", str(h))
    monkeypatch.setenv("CODEVIRA_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr(paths_mod, "get_global_home", lambda: h)
    # Nothing in this file may reach the real launchd or ~/Library/LaunchAgents.
    monkeypatch.setattr(svc_mod, "default_runner", _no_real_launchctl)
    monkeypatch.setattr(
        svc_mod, "default_plist_path", lambda: tmp_path / "REAL-NEVER" / "x.plist"
    )
    yield h
    # Teardown: never leave a daemon behind, whatever the test did.
    info = lc.read_info()
    if info is not None and lc.pid_alive(info["pid"]):
        try:
            _procs.terminate(info["pid"], force=True)
        except OSError:
            pass
    for pid in list(lc._children):
        try:
            _procs.terminate(pid, force=True)
        except OSError:
            pass
        lc._children[pid].wait()
    lc._children.clear()


def _assert_mode(path, mode):
    """Windows has no POSIX mode bits to check; there the ACL of the user's
    profile folder is what keeps these files private."""
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == mode, path.name


class FakeLaunchctl:
    """Records every launchctl call; ``loaded`` controls what ``print`` says."""

    def __init__(self, loaded: bool = False, fail: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.loaded = loaded
        self.fail = fail
        self.hook = None

    def __call__(self, argv):
        self.calls.append(argv)
        sub = argv[1]
        rc = 0
        if sub == "print":
            rc = 0 if self.loaded else 113
        elif sub == self.fail:
            rc = 5
        elif sub == "bootstrap":
            self.loaded = True
        elif sub == "bootout":
            self.loaded = False
        if self.hook and sub == "kickstart":
            self.hook()
        return subprocess.CompletedProcess(argv, rc, "", "boom" if rc else "")

    def verbs(self) -> list[str]:
        return [c[1] for c in self.calls]


@pytest.fixture
def plist(tmp_path):
    return tmp_path / "LaunchAgents" / "com.codevira.daemon.plist"


def _ctl(plist, runner=None, platform="darwin"):
    return ServiceCtl(
        plist=plist, runner=runner or FakeLaunchctl(), platform=platform, uid=501
    )


def _foreign_listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    return s, s.getsockname()[1]


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _write_info(home: Path, pid: int, port: int = 1, version: str = "4.3.0") -> None:
    d = home / "daemon"
    d.mkdir(parents=True, exist_ok=True)
    (d / "daemon.json").write_text(
        json.dumps({"pid": pid, "port": port, "version": version, "started_at": "x"})
    )


def _auth_status(port: int, token: str) -> int:
    return httpx.post(
        f"http://127.0.0.1:{port}/mcp",
        headers={"Authorization": f"Bearer {token}"},
        content=b"{}",
        timeout=5,
    ).status_code


# ── start / stop / status / restart on a real daemon ────────────────────────


class TestRealLifecycle:
    def test_start_status_stop(self, home):
        info = lc.start(port=0, timeout=30)
        assert info["action"] == "started"
        st = lc.status(_ctl(Path("/nonexistent/x.plist")))
        assert st["running"] and st["pid"] == info["pid"] and st["port"] == info["port"]
        assert st["version"] == st["installed_version"] and not st["version_mismatch"]
        assert (home / "logs" / "daemon.log").exists()
        _assert_mode(home / "daemon" / "daemon.json", 0o600)

        res = lc.stop(timeout=15)
        assert res["stopped"] and res["pid"] == info["pid"]
        assert not lc.pid_alive(info["pid"])
        assert not (home / "daemon" / "daemon.json").exists()
        assert lc.status(_ctl(Path("/nonexistent/x.plist")))["running"] is False

    def test_start_is_idempotent(self):
        a = lc.start(port=0, timeout=30)
        b = lc.start(timeout=30)
        assert b["action"] == "already_running"
        assert b["pid"] == a["pid"] and b["port"] == a["port"]

    def test_restart_changes_pid_keeps_port(self):
        a = lc.start(port=0, timeout=30)
        b = lc.restart(timeout=30)
        assert b["action"] == "restarted"
        assert b["pid"] != a["pid"] and b["port"] == a["port"]
        assert not lc.pid_alive(a["pid"])

    def test_stop_when_nothing_runs_is_not_an_error(self):
        res = lc.stop()
        assert res["stopped"] is False and "not running" in res["note"]

    def test_ensure_daemon_running_starts_then_reuses(self):
        a = lc.ensure_daemon_running(timeout=30, port=0)
        b = lc.ensure_daemon_running(timeout=30)
        assert a["pid"] == b["pid"]

    def test_cli_exit_codes_and_json(self, home, capsys):
        from mcp_server.cli_daemon import cmd_daemon

        ns = lambda **k: Namespace(timeout=30.0, port=0, json=False, **k)  # noqa: E731
        assert cmd_daemon(ns(daemon_action="status")) == 3
        assert cmd_daemon(ns(daemon_action="start")) == 0
        capsys.readouterr()
        assert cmd_daemon(Namespace(daemon_action="status", json=True)) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["running"] is True and data["pid"] > 0
        assert cmd_daemon(Namespace(daemon_action="stop", timeout=15.0)) == 0
        capsys.readouterr()
        assert cmd_daemon(Namespace(daemon_action="status", json=True)) == 3
        assert json.loads(capsys.readouterr().out)["state"] == "stopped"

    def test_the_real_cli_binary_works_end_to_end(self, home):
        env = dict(os.environ, PYTHONPATH=str(REPO))

        def run(*a):
            return subprocess.run(
                [sys.executable, "-m", "mcp_server", "daemon", *a],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )

        assert run("status").returncode == 3
        try:
            r = run("start", "--port", "0", "--timeout", "30")
            assert r.returncode == 0, r.stderr
            assert run("status").returncode == 0
        finally:
            assert run("stop").returncode == 0
        assert run("status").returncode == 3


# ── stale state ─────────────────────────────────────────────────────────────


class TestStaleState:
    def test_dead_pid_in_daemon_json_is_cleared_and_start_works(self, home):
        _write_info(home, _dead_pid(), port=1)
        assert lc.status(_ctl(Path("/x")))["running"] is False
        info = lc.start(port=0, timeout=30)
        assert info["action"] == "started"
        assert lc.read_info()["pid"] == info["pid"]

    def test_stop_reports_and_removes_a_stale_file(self, home):
        _write_info(home, _dead_pid())
        res = lc.stop()
        assert res["stopped"] is False and "stale" in res["note"]
        assert not (home / "daemon" / "daemon.json").exists()

    def test_garbage_daemon_json_is_cleared(self, home):
        d = home / "daemon"
        d.mkdir()
        (d / "daemon.json").write_text("{not json")
        info = lc.start(port=0, timeout=30)
        assert info["action"] == "started"

    def test_reused_pid_is_never_signalled(self, home):
        """daemon.json names a LIVE pid that belongs to an unrelated program."""
        bystander = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"]
        )
        try:
            _write_info(home, bystander.pid, port=1)
            res = lc.stop(timeout=2)
            assert res["stopped"] is False and "left alone" in res["note"]
            time.sleep(0.2)
            assert bystander.poll() is None, "stop killed an unrelated process"
            assert not (home / "daemon" / "daemon.json").exists()
        finally:
            bystander.kill()
            bystander.wait()

    def test_foreign_process_on_the_port_is_reported_and_left_alone(self, home):
        s, port = _foreign_listener()
        try:
            with pytest.raises(lc.DaemonError, match="already in use by another"):
                lc.start(port=port, timeout=5)
            # still ours to hold: nothing was killed, nothing was written
            assert s.fileno() != -1
            s.settimeout(0.1)
            assert not (home / "daemon" / "daemon.json").exists()
        finally:
            s.close()

    def test_second_home_on_a_codevira_ports_is_named_as_codevira(
        self, home, tmp_path, monkeypatch
    ):
        a = lc.start(port=0, timeout=30)
        other = tmp_path / "other-home"
        other.mkdir()
        monkeypatch.setenv("CODEVIRA_HOME", str(other))
        monkeypatch.setattr(paths_mod, "get_global_home", lambda: other)
        with pytest.raises(lc.DaemonError, match="another codevira daemon"):
            lc.start(port=a["port"], timeout=5)

    def test_token_file_missing_is_recreated_and_loose_perms_fixed(self, home):
        lc.start(port=0, timeout=30)
        tok = home / "daemon" / "token"
        tok.write_text("")  # empty == unusable
        tok.chmod(0o644)
        lc.start(timeout=30)  # idempotent path still repairs the token file
        assert tok.read_text().strip()
        _assert_mode(tok, 0o600)
        tok.unlink()
        assert lc.token()
        _assert_mode(tok, 0o600)


# ── version check on upgrade ────────────────────────────────────────────────

OLD_VERSION_LAUNCHER = textwrap.dedent(
    """
    import sys
    import mcp_server
    mcp_server.__version__ = "0.0.1"   # a daemon left over from before an upgrade
    from mcp_server.daemon import run_daemon
    sys.exit(run_daemon(port=0))
    """
)


def _start_old_daemon(home: Path, tmp_path: Path) -> subprocess.Popen:
    script = tmp_path / "old_launcher.py"
    script.write_text(OLD_VERSION_LAUNCHER)
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(REPO)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    lc._children[proc.pid] = proc  # we are its parent: reap it, no zombie
    deadline = time.time() + 60
    while time.time() < deadline:
        run = lc.find_running()
        if run is not None:
            return proc
        time.sleep(0.1)
    proc.kill()
    raise RuntimeError("old-version daemon never came up")


class TestVersionUpgrade:
    def test_status_reports_but_does_not_restart(self, home, tmp_path):
        proc = _start_old_daemon(home, tmp_path)
        try:
            st = lc.status(_ctl(Path("/x")))
            assert st["running"] and st["version"] == "0.0.1"
            assert st["version_mismatch"] is True
            assert proc.poll() is None  # status is read-only
        finally:
            proc.terminate()
            proc.wait(timeout=15)

    def test_start_restarts_an_old_daemon(self, home, tmp_path):
        proc = _start_old_daemon(home, tmp_path)
        try:
            old = lc.find_running()
            new = lc.start(timeout=30)
            assert new["action"] == "restarted"
            assert new["version"] == lc.installed_version()
            assert new["pid"] != old["pid"] and new["port"] == old["port"]
            proc.wait(timeout=15)  # the old one really exited
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_ensure_daemon_running_also_upgrades(self, home, tmp_path):
        proc = _start_old_daemon(home, tmp_path)
        try:
            info = lc.ensure_daemon_running(timeout=30)
            assert info["version"] == lc.installed_version()
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_with_launchd_the_restart_is_kickstart_k(self, home, tmp_path, plist):
        proc = _start_old_daemon(home, tmp_path)
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({"Label": svc_mod.LABEL}))
        fake = FakeLaunchctl(loaded=True)

        def kickstart():  # what `launchctl kickstart -k` does: replace the process
            proc.terminate()
            proc.wait(timeout=15)
            lc._spawn(0, 30)

        fake.hook = kickstart
        try:
            new = lc.start(timeout=30, service=_ctl(plist, fake))
        finally:
            if proc.poll() is None:
                proc.kill()
        assert ["launchctl", "kickstart", "-k", f"gui/501/{svc_mod.label()}"] in (
            fake.calls
        )
        assert new["action"] == "restarted" and new["version"] == lc.installed_version()


# ── token ───────────────────────────────────────────────────────────────────


class TestToken:
    def test_token_matches_the_file(self, home):
        t = lc.token()
        assert t == (home / "daemon" / "token").read_text().strip()
        _assert_mode(home / "daemon" / "token", 0o600)

    def test_rotate_takes_effect_without_a_restart(self, home):
        info = lc.start(port=0, timeout=30)
        old = lc.token()
        assert _auth_status(info["port"], old) != 401
        res = lc.rotate_token()
        assert res["token"] != old and res["restarted"] is False
        _assert_mode(home / "daemon" / "token", 0o600)
        assert _auth_status(info["port"], old) == 401
        assert _auth_status(info["port"], res["token"]) != 401
        assert lc.find_running()["pid"] == info["pid"], "daemon was restarted"

    def test_rotate_with_no_daemon_just_writes(self, home):
        res = lc.rotate_token()
        assert res["daemon_running"] is False
        assert lc.token() == res["token"]

    def test_deleting_the_token_file_does_not_lock_the_daemon(self, home):
        info = lc.start(port=0, timeout=30)
        tok = lc.token()
        (home / "daemon" / "token").unlink()
        assert _auth_status(info["port"], tok) != 401


# ── launchd ─────────────────────────────────────────────────────────────────


class TestPlist:
    def test_content(self, home):
        p = svc_mod.build_plist(7117)
        assert p["Label"] == svc_mod.label()
        assert p["RunAtLoad"] is True
        assert p["KeepAlive"] == {"SuccessfulExit": False}  # crash -> restart
        assert p["ThrottleInterval"] == svc_mod.THROTTLE_S >= 5
        args = p["ProgramArguments"]
        assert args[:4] == [sys.executable, "-m", "mcp_server", "daemon"]
        assert os.path.isabs(args[0]) and args[-2:] == ["--port", "7117"]
        log = str(home / "logs" / "daemon.log")
        assert p["StandardOutPath"] == p["StandardErrorPath"] == log
        assert p["EnvironmentVariables"]["CODEVIRA_HOME"] == str(home)

    def test_distinct_from_the_serve_agent(self):
        from mcp_server import launchd

        assert svc_mod.LABEL != launchd._PLIST_LABEL


class TestInstall:
    def test_install_writes_plist_and_loads_it(self, home, plist):
        fake = FakeLaunchctl()
        res = lc.install(port=0, timeout=0.2, service=_ctl(plist, fake))
        assert res["running"] is False  # launchctl is fake: nothing really starts
        data = plistlib.loads(plist.read_bytes())
        assert data["Label"] == svc_mod.label()
        assert data["ProgramArguments"][-2:] == ["--port", "0"]
        # replace-then-load, into the per-user GUI domain, using the plist we wrote
        assert fake.calls == [
            ["launchctl", "bootout", f"gui/501/{svc_mod.label()}"],
            ["launchctl", "bootstrap", "gui/501", str(plist)],
        ]

    def test_uninstall_unloads_and_removes(self, home, plist):
        fake = FakeLaunchctl()
        lc.install(port=0, timeout=0.1, service=_ctl(plist, fake))
        fake.calls.clear()
        assert lc.uninstall(_ctl(plist, fake)) is True
        assert not plist.exists()
        assert fake.calls == [["launchctl", "bootout", f"gui/501/{svc_mod.label()}"]]
        assert lc.uninstall(_ctl(plist, fake)) is False  # idempotent

    def test_launchctl_failure_is_an_error_not_a_crash(self, home, plist):
        fake = FakeLaunchctl(fail="bootstrap")
        with pytest.raises(lc.DaemonError, match="bootstrap failed"):
            lc.install(port=0, timeout=0.1, service=_ctl(plist, fake))

    def test_start_with_agent_installed_goes_through_launchd(self, home, plist):
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({"Label": svc_mod.LABEL}))
        fake = FakeLaunchctl(loaded=False)
        with pytest.raises(lc.DaemonError, match="launchd started the agent"):
            lc.start(timeout=0.3, service=_ctl(plist, fake))
        assert "bootstrap" in fake.verbs()

    def test_stop_with_agent_loaded_unloads_instead_of_signalling(self, home, plist):
        """Signalling a launchd-owned process would just be KeepAlive'd back."""
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({"Label": svc_mod.LABEL}))
        info = lc.start(port=0, timeout=30)  # a real daemon standing in for it
        fake = FakeLaunchctl(loaded=True)
        try:
            res = lc.stop(timeout=0.5, service=_ctl(plist, fake))
            assert "bootout" in fake.verbs() and res["stopped"]
        finally:
            _procs.terminate(info["pid"], force=True)

    def test_status_shows_agent_state(self, home, plist):
        st = lc.status(_ctl(plist))
        assert st["agent_installed"] is False
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({"Label": svc_mod.LABEL}))
        st = lc.status(_ctl(plist, FakeLaunchctl(loaded=True)))
        assert st["agent_installed"] and st["agent_loaded"]


class TestNotMacos:
    def test_service_refuses_with_a_clear_message(self, plist):
        ctl = _ctl(plist, platform="linux")
        assert ctl.supported is False and ctl.installed() is False
        with pytest.raises(svc_mod.ServiceUnsupportedError, match="only on macOS"):
            ctl.install(7117)
        assert not plist.exists()

    def test_cli_install_is_a_clean_nonzero_exit(self, home, monkeypatch, capsys):
        from mcp_server.cli_daemon import cmd_daemon

        monkeypatch.setattr(sys, "platform", "linux")
        for action in ("install", "uninstall"):
            rc = cmd_daemon(Namespace(daemon_action=action, port=None, timeout=1.0))
            assert rc == 2
            err = capsys.readouterr().err
            assert "macOS" in err and "codevira daemon start" in err

    def test_status_works_off_macos(self, home, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        st = lc.status()
        assert st["agent_supported"] is False and st["agent_installed"] is False


# ── per-agent session id ────────────────────────────────────────────────────


def _project(tmp: Path) -> Path:
    (tmp / ".codevira").mkdir(parents=True)
    (tmp / ".codevira" / "config.yaml").write_text("project:\n  name: sess\n")
    return tmp.resolve()


async def _record(url, token, project, session, marker):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {"Authorization": f"Bearer {token}", "X-Codevira-Project": str(project)}
    if session is not None:
        headers["X-Codevira-Session"] = session
    async with streamablehttp_client(url + "/mcp", headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(
                "record_decision",
                {
                    "title": f"t {marker}",
                    "decision": f"{marker} unique-{marker}-body words",
                    "rationale": f"because {marker}",
                    "tags": ["sess-test"],
                },
            )
            return json.loads(res.content[0].text)


def _sessions_by_marker(project: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (project / ".codevira" / "decisions.jsonl").read_text().splitlines():
        if line.strip():
            rec = json.loads(line)
            out[rec.get("decision", "").split()[0]] = rec.get("session_id", "")
    return out


class TestSessionHeader:
    def test_two_agents_same_project_get_their_own_session_ids(self, home, tmp_path):
        info = lc.start(port=0, timeout=30)
        url, tok = f"http://127.0.0.1:{info['port']}", lc.token()
        proj = _project(tmp_path / "proj")

        async def go():
            return await asyncio.gather(
                _record(url, tok, proj, "agent-claude-1", "mkA1"),
                _record(url, tok, proj, "agent-cursor-2", "mkB2"),
                _record(url, tok, proj, "agent-claude-1", "mkA3"),
            )

        asyncio.run(go())
        got = _sessions_by_marker(proj)
        assert got["mkA1"] == "agent-claude-1"
        assert got["mkA3"] == "agent-claude-1"
        assert got["mkB2"] == "agent-cursor-2"

    def test_absent_header_keeps_the_current_behaviour(self, home, tmp_path):
        info = lc.start(port=0, timeout=30)
        url, tok = f"http://127.0.0.1:{info['port']}", lc.token()
        proj = _project(tmp_path / "proj")
        asyncio.run(_record(url, tok, proj, None, "mkNone1"))
        asyncio.run(_record(url, tok, proj, None, "mkNone2"))
        got = _sessions_by_marker(proj)
        assert got["mkNone1"].startswith("ad-hoc-")
        assert got["mkNone1"] == got["mkNone2"]  # process-stable fallback

    @pytest.mark.parametrize("bad", ["has space", "a" * 200, "semi;colon", "../x"])
    def test_unusable_header_is_ignored_not_trusted(self, home, tmp_path, bad):
        info = lc.start(port=0, timeout=30)
        url, tok = f"http://127.0.0.1:{info['port']}", lc.token()
        proj = _project(tmp_path / "proj")
        asyncio.run(_record(url, tok, proj, bad, "mkBad"))
        assert _sessions_by_marker(proj)["mkBad"].startswith("ad-hoc-")

    def test_clean_session_id_rules(self):
        assert paths_mod.clean_session_id("abc-1.2_3:x") == "abc-1.2_3:x"
        assert paths_mod.clean_session_id("  padded ") == "padded"
        assert paths_mod.clean_session_id("") is None
        assert paths_mod.clean_session_id(None) is None
        assert paths_mod.clean_session_id("a b") is None

    def test_a_worker_thread_keeps_the_request_session(self):
        import threading

        from mcp_server.storage import decisions_store

        seen: list[str] = []
        with paths_mod.bound_session("sess-xyz"):
            fn = paths_mod.with_current_project(
                lambda: seen.append(decisions_store.default_session_id())
            )
        t = threading.Thread(target=fn)
        t.start()
        t.join()
        assert seen == ["sess-xyz"]
        assert paths_mod.current_request_session() is None  # binding is restored


# ── upgrade: the daemon restarts itself when its installed code changes ─────


class TestRestartAfterUpgrade:
    def test_watch_fires_once_on_a_version_change(self):
        import threading

        from mcp_server.daemon import watch_for_upgrade

        seq = iter(["4.3.0", "4.3.0", None, "4.3.0", "4.4.0", "4.5.0"])
        seen = []
        watch_for_upgrade(
            lambda old, new: seen.append((old, new)),
            threading.Event(),
            read=lambda: next(seq),
            interval=0.001,
        )
        assert seen == [("4.3.0", "4.4.0")]

    def test_watch_stays_quiet_while_the_version_holds(self):
        import threading

        from mcp_server.daemon import watch_for_upgrade

        stop = threading.Event()
        calls = []

        def read():
            calls.append(1)
            if len(calls) > 20:
                stop.set()
            return "4.3.0"

        seen = []
        watch_for_upgrade(lambda o, n: seen.append(n), stop, read=read, interval=0.001)
        assert seen == [] and len(calls) > 20

    def test_reads_the_real_package_version(self):
        from mcp_server import __version__
        from mcp_server.daemon import installed_version_on_disk

        assert installed_version_on_disk() == __version__

    def test_running_daemon_reexecs_itself_after_an_upgrade(self, tmp_path):
        """Same pid (launchd keeps tracking it), fresh process, same port, and
        the old token still works: no client has to be reconfigured."""
        import httpx
        from test_daemon import _start_daemon, _stop_daemon

        vfile = tmp_path / "version.py"
        vfile.write_text('__version__ = "1.0.0"\n')
        (tmp_path / "d").mkdir()
        after = None
        d = _start_daemon(
            tmp_path / "d",
            env_extra={
                "CODEVIRA_DAEMON_VERSION_FILE": str(vfile),
                "CODEVIRA_DAEMON_UPGRADE_CHECK_S": "0.2",
            },
        )
        try:
            port = d.info["port"]
            url = f"http://127.0.0.1:{port}/health"
            first = httpx.get(url, timeout=5).json()
            time.sleep(1.0)
            vfile.write_text('__version__ = "1.0.1"\n')
            deadline = time.time() + 30
            after = None
            while time.time() < deadline:
                try:
                    h = httpx.get(url, timeout=2).json()
                    if h["uptime_s"] < first["uptime_s"] + 0.5:
                        after = h
                        break
                except (httpx.HTTPError, ValueError, KeyError):
                    pass
                time.sleep(0.1)
            assert after is not None, (
                "daemon did not restart after the upgrade. Its output:\n"
                + "".join(d.output)[-3000:]
            )
            if sys.platform == "win32":
                # Windows cannot replace a process image, so a replacement
                # with a new pid takes over and the old daemon exits.
                assert after["pid"] != first["pid"] == d.proc.pid
                d.proc.wait(timeout=15)
            else:
                assert after["pid"] == first["pid"] == d.proc.pid
                assert d.proc.poll() is None
            r = httpx.post(
                f"http://127.0.0.1:{port}/mcp",
                headers={
                    "Authorization": f"Bearer {d.token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                content='{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
                timeout=10,
            )
            assert r.status_code == 200
        finally:
            _stop_daemon(d)
            if after is not None:
                _procs.terminate(after["pid"], force=True)


# ── the daemon log stays bounded ───────────────────────────────────────────


class TestLogRotation:
    def test_small_log_is_left_alone(self, tmp_path):
        from mcp_server.daemon import rotate_log

        log = tmp_path / "daemon.log"
        log.write_bytes(b"x" * 100)
        assert rotate_log(log, 1000) is False
        assert log.read_bytes() == b"x" * 100
        assert not (tmp_path / "daemon.log.1").exists()

    def test_big_log_rotates_and_an_append_writer_keeps_working(self, tmp_path):
        """The writer (launchd / `daemon start`) holds the file open in append
        mode; after rotation its next line must land at the start of the now
        empty file, not after a hole of NUL bytes."""
        from mcp_server.daemon import rotate_log

        log = tmp_path / "daemon.log"
        with open(log, "ab", buffering=0) as w:
            w.write(b"old line\n" * 200)
            assert rotate_log(log, 1000) is True
            w.write(b"new line\n")
        assert log.read_bytes() == b"new line\n"
        assert (tmp_path / "daemon.log.1").read_bytes() == b"old line\n" * 200

    def test_only_keep_generations_survive(self, tmp_path):
        from mcp_server.daemon import rotate_log

        log = tmp_path / "daemon.log"
        for gen in (b"a", b"b", b"c", b"d"):
            log.write_bytes(gen * 2000)
            assert rotate_log(log, 1000, keep=2)
        assert (tmp_path / "daemon.log.1").read_bytes() == b"d" * 2000
        assert (tmp_path / "daemon.log.2").read_bytes() == b"c" * 2000
        assert not (tmp_path / "daemon.log.3").exists()

    def test_missing_log_is_not_an_error(self, tmp_path):
        from mcp_server.daemon import rotate_log

        assert rotate_log(tmp_path / "nope.log", 10) is False

    def test_missing_log_is_not_reported_on_every_check(self, tmp_path, caplog):
        """A daemon run in a terminal has no log file. Warning on each check
        (every 0.2 s in the upgrade test) filled a pipe nobody read, and the
        daemon then blocked on its "restarting" line and never restarted."""
        import logging

        from mcp_server.daemon import rotate_log

        with caplog.at_level(logging.WARNING, logger="codevira.daemon"):
            for _ in range(5):
                rotate_log(tmp_path / "logs" / "daemon.log", 10)
        assert caplog.records == []

    def test_running_daemon_bounds_its_log(self, tmp_path):
        import httpx
        from test_daemon import _start_daemon, _stop_daemon

        (tmp_path / "d").mkdir()
        d = _start_daemon(
            tmp_path / "d",
            env_extra={
                "CODEVIRA_DAEMON_LOG_MAX_BYTES": "2048",
                "CODEVIRA_DAEMON_UPGRADE_CHECK_S": "0.2",
            },
        )
        try:
            log = d.home / "logs" / "daemon.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_bytes(b"z" * 50_000)
            deadline = time.time() + 20
            while time.time() < deadline and log.stat().st_size > 2048:
                time.sleep(0.1)
            assert log.stat().st_size <= 2048
            assert (log.parent / "daemon.log.1").stat().st_size == 50_000
            assert (
                httpx.get(
                    f"http://127.0.0.1:{d.info['port']}/health", timeout=5
                ).json()["status"]
                == "ok"
            )
        finally:
            _stop_daemon(d)


# ── the suite can never reach the user's real launchd agent ─────────────────


def test_suite_runs_under_its_own_launchd_label_and_folder():
    """A full run once unloaded the user's real com.codevira.daemon: launchd
    labels are global, and the plist path came from the real HOME."""
    assert svc_mod.label() != svc_mod.LABEL
    real = Path.home() / "Library" / "LaunchAgents"
    assert real not in _REAL_DEFAULT_PLIST_PATH().parents
    assert svc_mod.ServiceCtl()._target.endswith(svc_mod.label())


def test_label_and_folder_default_to_the_real_install(monkeypatch):
    monkeypatch.delenv(svc_mod.LABEL_ENV, raising=False)
    monkeypatch.delenv(svc_mod.AGENTS_DIR_ENV, raising=False)
    assert svc_mod.label() == "com.codevira.daemon"
    if sys.platform == "win32":  # the scheduled task's definition file
        expected = paths_mod.get_global_home() / "daemon"
        assert _REAL_DEFAULT_PLIST_PATH() == expected / "com.codevira.daemon.task.xml"
    else:
        assert _REAL_DEFAULT_PLIST_PATH() == (
            Path.home() / "Library" / "LaunchAgents" / "com.codevira.daemon.plist"
        )


# ── per-request IDE (provenance) ───────────────────────────────────────────


async def _record_as(url, token, project, ide, marker):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {"Authorization": f"Bearer {token}", "X-Codevira-Project": str(project)}
    if ide is not None:
        headers["X-Codevira-IDE"] = ide
    async with streamablehttp_client(url + "/mcp", headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(
                "record_decision",
                {"decision": f"{marker} unique-{marker}-body words", "tags": ["ide"]},
            )
            return json.loads(res.content[0].text)


def _ide_by_marker(project: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (project / ".codevira" / "decisions.jsonl").read_text().splitlines():
        if line.strip():
            rec = json.loads(line)
            out[rec.get("decision", "").split()[0]] = (rec.get("origin") or {}).get(
                "ide", ""
            )
    return out


class TestIdeHeader:
    """4.3.1 item 2: records written through the shared daemon named the tool
    "unknown". stdio entries pass CODEVIRA_IDE as an env var; an HTTP entry
    cannot, so each daemon entry now sends ``X-Codevira-IDE``."""

    def test_each_client_header_lands_in_origin(self, home, tmp_path, monkeypatch):
        # The daemon inherits this env. The header must win over it, because
        # one daemon serves every tool and its own env names none of them.
        monkeypatch.setenv("CODEVIRA_IDE", "daemon_env_value")
        info = lc.start(port=0, timeout=30)
        url, tok = f"http://127.0.0.1:{info['port']}", lc.token()
        proj = _project(tmp_path / "proj")

        async def go():
            for ide, mk in [
                ("claude_code", "mkCC"),
                ("cursor", "mkCU"),
                ("antigravity", "mkAG"),
                ("codex", "mkCX"),
                ("claude_desktop", "mkCD"),
            ]:
                await _record_as(url, tok, proj, ide, mk)

        asyncio.run(go())
        got = _ide_by_marker(proj)
        assert got["mkCC"] == "claude_code"
        assert got["mkCU"] == "cursor"
        assert got["mkAG"] == "antigravity"
        assert got["mkCX"] == "codex"
        assert got["mkCD"] == "claude_desktop"

    @pytest.mark.parametrize("bad", ["has space", "x" * 100, "semi;colon", "../x"])
    def test_unusable_ide_header_is_ignored(self, home, tmp_path, monkeypatch, bad):
        monkeypatch.delenv("CODEVIRA_IDE", raising=False)
        info = lc.start(port=0, timeout=30)
        url, tok = f"http://127.0.0.1:{info['port']}", lc.token()
        proj = _project(tmp_path / "proj")
        asyncio.run(_record_as(url, tok, proj, bad, "mkBad"))
        assert _ide_by_marker(proj)["mkBad"] == "unknown"

    def test_bound_ide_beats_env_and_reaches_worker_threads(self, monkeypatch):
        import threading

        from mcp_server.storage import origin

        monkeypatch.setenv("CODEVIRA_IDE", "from_env")
        assert origin.current_origin()["ide"] == "from_env"  # stdio unchanged
        seen: list[str] = []
        with paths_mod.bound_ide("cursor"):
            assert origin.current_origin()["ide"] == "cursor"
            fn = paths_mod.with_current_project(
                lambda: seen.append(origin.current_origin()["ide"])
            )
        t = threading.Thread(target=fn)
        t.start()
        t.join()
        assert seen == ["cursor"]
        assert paths_mod.current_request_ide() is None  # binding is restored

    def test_clean_ide_rules(self):
        assert paths_mod.clean_ide("claude_code") == "claude_code"
        assert paths_mod.clean_ide("  Cursor ") == "cursor"
        assert paths_mod.clean_ide("") is None
        assert paths_mod.clean_ide(None) is None
        assert paths_mod.clean_ide("a b") is None
        assert paths_mod.clean_ide("x" * 33) is None

    def test_desktop_connect_bridge_forwards_its_ide(self, monkeypatch):
        import contextlib
        import io

        from mcp_server import cli_connect, egress

        sent: list[dict] = []

        class _Resp:
            headers = {"Content-Type": "application/json"}

            def read(self):
                return b""

        @contextlib.contextmanager
        def fake_open(url, *, data, headers, timeout):
            sent.append(dict(headers))
            yield _Resp()

        monkeypatch.setattr(egress, "open_loopback", fake_open)
        monkeypatch.setenv("CODEVIRA_IDE", "claude_desktop")
        fwd = cli_connect.Forwarder(
            "http://127.0.0.1:1/mcp", "tok", "/p", io.StringIO()
        )
        fwd.forward('{"jsonrpc":"2.0","method":"notifications/initialized"}', {})
        assert sent and sent[0].get("X-Codevira-IDE") == "claude_desktop"
