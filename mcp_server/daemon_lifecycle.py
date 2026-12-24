"""
daemon_lifecycle.py — start / stop / status / restart / install for the daemon.

Facts this module relies on (all written by ``daemon.py``):
  * ``<CODEVIRA_HOME>/daemon/daemon.json`` holds pid, port, version.
  * ``GET /health`` on that port answers {server, version, pid, uptime_s, ...}.

Safety rules, each tested:
  * Never signal a pid we have not verified is OUR daemon (``/health`` reports
    the same pid, or ``ps`` shows a codevira daemon command line). A stale
    daemon.json whose pid was reused by another program is cleaned up, never
    killed through.
  * Never kill whatever holds the port: if the port is busy and it is not our
    daemon, say so and stop.
  * A daemon whose version differs from the installed package (an upgrade) is
    restarted by ``start`` / ``ensure_daemon_running``; ``status`` only reports.
  * With the launchd agent installed, launchd owns the process: start/stop go
    through ``launchctl`` so KeepAlive does not fight us. The Windows logon
    task only runs ``daemon start``, so start/stop stay with this module.

``ensure_daemon_running`` is the one call other code (the stdio connector)
should use: it returns a small info dict, never prints, and raises
``DaemonError`` with an actionable message.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from mcp_server import _procs, egress
from mcp_server.daemon import (
    DEFAULT_PORT,
    daemon_dir,
    get_or_create_token,
    info_path,
    token_path,
)
from mcp_server.daemon_service import ServiceCtl, ServiceError, log_path

DEFAULT_TIMEOUT_S = 10.0
_POLL_S = 0.1
#: Health checks / stop requests tried before `stop` falls back to killing.
_STOP_ATTEMPTS = 3

#: Children this process spawned, so a dead one is reaped (a zombie still
#: answers ``kill(pid, 0)``).
_children: dict[int, subprocess.Popen[bytes]] = {}


class DaemonError(RuntimeError):
    """An actionable failure; the message is shown to the user as-is."""


# ---------------------------------------------------------------------------
# State probes
# ---------------------------------------------------------------------------


def installed_version() -> str:
    from mcp_server import __version__

    return __version__


def read_info() -> dict[str, Any] | None:
    """daemon.json as a dict with int ``pid`` and ``port``, else None."""
    try:
        info = json.loads(info_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    pid, port = info.get("pid"), info.get("port")
    if not (isinstance(pid, int) and pid > 0 and isinstance(port, int) and port > 0):
        return None
    return info


def pid_alive(pid: int) -> bool:
    child = _children.get(pid)
    if child is not None:
        if child.poll() is not None:
            _children.pop(pid, None)
            return False
        return True
    return _procs.pid_alive(pid)


def _is_daemon_process(pid: int) -> bool:
    """Is ``pid`` running a codevira daemon? (Health-less check.)"""
    out = _procs.command_line(pid)
    return "daemon" in out and ("mcp_server" in out or "codevira" in out)


def probe(port: int) -> dict[str, Any] | None:
    """/health of a codevira daemon on ``port``, else None."""
    health = egress.get_loopback_json(port, "/health")
    if health and health.get("server") == "codevira-daemon":
        return health
    return None


def find_running() -> dict[str, Any] | None:
    """The live daemon this home owns (pid verified by /health), else None."""
    info = read_info()
    if info is None:
        return None
    health = probe(info["port"])
    if health is None or health.get("pid") != info["pid"]:
        return None
    return {
        **info,
        "version": health.get("version", info.get("version")),
        **{
            k: health[k]
            for k in ("uptime_s", "bound_projects", "token_reload")
            if k in health
        },
    }


def clear_stale_info() -> bool:
    """Delete daemon.json when it describes nothing alive (or is garbage).

    Returns True if a file was removed. A live pid is left alone even when it
    is not answering yet: it may be mid-startup.
    """
    path = info_path()
    if not path.exists():
        return False
    info = read_info()
    if info is not None and pid_alive(info["pid"]):
        if find_running() is not None or _is_daemon_process(info["pid"]):
            return False
        # pid reused by an unrelated program: the file is stale.
    with contextlib.suppress(OSError):
        path.unlink()
        return True
    return False


def _service(service: ServiceCtl | None) -> ServiceCtl:
    return service or ServiceCtl()


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def status(service: ServiceCtl | None = None) -> dict[str, Any]:
    svc = _service(service)
    run = find_running()
    info = read_info()
    out: dict[str, Any] = {
        "running": run is not None,
        "installed_version": installed_version(),
        "agent_supported": svc.supported,
        "agent_kind": svc.kind,
        "agent_installed": svc.installed(),
        "agent_loaded": svc.loaded() if svc.installed() else False,
        "log": str(log_path()),
    }
    if run is not None:
        out.update(
            pid=run["pid"],
            port=run["port"],
            version=run["version"],
            started_at=run.get("started_at"),
            uptime_s=run.get("uptime_s"),
            bound_projects=run.get("bound_projects"),
            version_mismatch=run["version"] != installed_version(),
        )
    else:
        out["state"] = "stopped"
        if info is not None and pid_alive(info["pid"]):
            out["state"] = "unresponsive"
            out["pid"] = info["pid"]
            out["port"] = info["port"]
    return out


# ---------------------------------------------------------------------------
# start / stop / restart
# ---------------------------------------------------------------------------


def _wait_healthy(
    timeout: float, *, not_pid: int | None = None, pid: int | None = None
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    while True:
        run = find_running()
        if run is not None and (not_pid is None or run["pid"] != not_pid):
            if pid is None or run["pid"] == pid:
                return run
        if time.monotonic() >= deadline:
            return None
        time.sleep(_POLL_S)


def _log_tail_since(offset: int, lines: int = 15) -> str:
    try:
        with open(log_path(), "rb") as fh:
            fh.seek(offset)
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])


def _spawn(port: int, timeout: float) -> dict[str, Any]:
    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    offset = log.stat().st_size if log.exists() else 0
    from mcp_server.paths import get_global_home

    # The child must run the SAME code as this process (else an upgrade check
    # could restart into an older copy forever): put our package root first.
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (pkg_root, env.get("PYTHONPATH", "")) if p
    )
    python = _procs.python_executable(env)
    with open(log, "ab") as out:
        child = subprocess.Popen(
            [python, "-m", "mcp_server", "daemon", "run", "--port", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            cwd=str(get_global_home()),
            env=env,
            close_fds=True,
            **_procs.detached_popen_kwargs(),
        )
    _children[child.pid] = child
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child.poll() is not None:
            _children.pop(child.pid, None)
            raise DaemonError(
                f"The daemon exited immediately (code {child.returncode}).\n"
                f"{_log_tail_since(offset)}\nFull log: {log}"
            )
        run = find_running()
        if run is not None and run["pid"] == child.pid:
            return run
        time.sleep(_POLL_S)
    with contextlib.suppress(OSError):
        child.terminate()
    raise DaemonError(
        f"The daemon did not answer on /health within {timeout:g}s, so it was "
        f"stopped. Try `codevira daemon start --timeout 30`, or read {log}."
    )


def _port_in_use_error(port: int) -> DaemonError:
    other = probe(port)
    if other is not None:
        who = (
            f"another codevira daemon (pid {other.get('pid')}), probably started "
            "with a different CODEVIRA_HOME"
        )
    else:
        who = "another program"
    return DaemonError(
        f"Port {port} is already in use by {who}. Nothing was started and "
        f"nothing was stopped. Fix: free the port, or use `--port <other>`."
    )


def start(
    port: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    service: ServiceCtl | None = None,
) -> dict[str, Any]:
    """Make sure a daemon is running. Idempotent. Returns its info + ``action``."""
    svc = _service(service)
    get_or_create_token()  # fixes a missing/loose token before anything starts

    run = find_running()
    if run is not None:
        if run["version"] != installed_version():
            return _restart_running(run, timeout, svc)
        return {**run, "action": "already_running"}

    stale = read_info()
    clear_stale_info()
    live = read_info()
    if live is not None:  # a live pid that is not answering yet
        pid = live["pid"]
        run = _wait_healthy(timeout, pid=pid)
        if run is not None:
            return {**run, "action": "already_running"}
        raise DaemonError(
            f"Process {pid} (from daemon.json) is alive but not answering on "
            f"/health. Run `codevira daemon stop`, then start again."
        )

    if svc.supervises and svc.installed():
        try:
            if svc.loaded():
                svc.kickstart()
            else:
                svc.bootstrap()
        except ServiceError as exc:
            raise DaemonError(str(exc)) from exc
        run = _wait_healthy(timeout)
        if run is None:
            raise DaemonError(
                "launchd started the agent but the daemon did not answer within "
                f"{timeout:g}s. See {log_path()}."
            )
        return {**run, "action": "started_via_launchd"}

    if port is None:
        port = stale["port"] if stale else DEFAULT_PORT
    if port != 0 and not egress.loopback_port_free(port):
        raise _port_in_use_error(port)
    return {**_spawn(port, timeout), "action": "started"}


def _signal_and_wait(pid: int, timeout: float) -> None:
    _procs.terminate(pid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(_POLL_S)
    _procs.terminate(pid, force=True)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(_POLL_S)
    raise DaemonError(f"Process {pid} would not exit even when forced.")


def _ask_to_shut_down(port: int) -> bool:
    """Ask the daemon to exit by itself, so buffered records are written."""
    try:
        with egress.open_loopback(
            f"http://127.0.0.1:{port}/shutdown",
            data=b"",
            headers={"Authorization": f"Bearer {get_or_create_token()}"},
            timeout=5,
        ):
            return True
    except egress.LoopbackError:  # an older daemon has no such route
        return False


def _gone_within(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)
    return True


def stop(
    timeout: float = DEFAULT_TIMEOUT_S, service: ServiceCtl | None = None
) -> dict[str, Any]:
    """Stop our daemon gracefully. Returns {stopped, pid, note}."""
    svc = _service(service)
    result: dict[str, Any] = {"stopped": False, "pid": None, "note": "not running"}

    if svc.supervises and svc.installed() and svc.loaded():
        # launchd would restart a signalled process; unload the agent instead.
        info = read_info()
        svc.bootout()
        if info is not None:
            deadline = time.monotonic() + timeout
            while pid_alive(info["pid"]) and time.monotonic() < deadline:
                time.sleep(_POLL_S)
        result.update(
            stopped=True,
            pid=info["pid"] if info else None,
            note="launchd agent unloaded (it starts again at next login or "
            "`codevira daemon start`)",
        )

    if sys.platform == "win32":
        # A supervisor (the logon task) restarts a daemon that exits; this
        # tells it the exit is a stop. Left alone, a later supervisor clears it.
        from mcp_server.daemon_supervisor import request_stop

        with contextlib.suppress(OSError):
            request_stop()

    info = read_info()
    if info is None:
        clear_stale_info()  # garbage file, if any
        return result
    pid = info["pid"]
    if not pid_alive(pid):
        clear_stale_info()
        result.update(note=f"stale daemon.json removed (pid {pid} was not running)")
        return result

    health = probe(info["port"])
    if sys.platform == "win32":
        # A busy machine can make one /health outlast its 2 s timeout, and a
        # miss here means killing a daemon that could have finished its writes.
        for _ in range(_STOP_ATTEMPTS - 1):
            if (health is not None and health.get("pid") == pid) or not pid_alive(pid):
                break
            time.sleep(_POLL_S)
            health = probe(info["port"])
    verified = (health is not None and health.get("pid") == pid) or _is_daemon_process(
        pid
    )
    if not verified:
        # The pid was reused by an unrelated program. Do NOT signal it.
        with contextlib.suppress(OSError):
            info_path().unlink()
        result.update(
            note=f"stale daemon.json removed: pid {pid} is not a codevira daemon "
            "and was left alone"
        )
        return result

    # Windows has no signal that lets the daemon finish its work, so ask it
    # first. The token goes only to a port that answered as this daemon.
    asked = False
    if sys.platform == "win32" and health is not None and health.get("pid") == pid:
        for _ in range(_STOP_ATTEMPTS):
            if _ask_to_shut_down(info["port"]):
                asked = True
                break
            if not pid_alive(pid):
                break  # it heard an earlier request whose reply was lost
            time.sleep(_POLL_S)
    if not (asked and _gone_within(pid, timeout)) and pid_alive(pid):
        _signal_and_wait(pid, timeout)
    with contextlib.suppress(OSError):
        cur = read_info()
        if cur is None or cur.get("pid") == pid:
            info_path().unlink()
    result.update(stopped=True, pid=pid, note="stopped")
    return result


def _restart_running(
    run: dict[str, Any], timeout: float, svc: ServiceCtl
) -> dict[str, Any]:
    old_pid = run["pid"]
    port = run["port"]
    if svc.supervises and svc.installed() and svc.loaded():
        try:
            svc.kickstart()
        except ServiceError as exc:
            raise DaemonError(str(exc)) from exc
        new = _wait_healthy(timeout, not_pid=old_pid)
        if new is None:
            raise DaemonError(
                f"launchd restarted the daemon but it did not answer within "
                f"{timeout:g}s. See {log_path()}."
            )
        return {**new, "action": "restarted"}
    from mcp_server.daemon_supervisor import RESTART_DELAY_S, supervisor_pid

    if sys.platform == "win32" and supervisor_pid() is not None:
        # Under the logon task's supervisor: let the daemon exit WITHOUT the
        # stop marker and the supervisor starts it again (kickstart, above).
        if not (_ask_to_shut_down(port) and _gone_within(old_pid, timeout)):
            _signal_and_wait(old_pid, timeout)
        new = _wait_healthy(timeout + RESTART_DELAY_S, not_pid=old_pid)
        if new is None:
            raise DaemonError(
                f"The daemon stopped but its supervisor did not start it again "
                f"within {timeout + RESTART_DELAY_S:g}s. See {log_path()}, or run "
                f"`codevira daemon start`."
            )
        return {**new, "action": "restarted"}
    stop(timeout, svc)
    return {**start(port, timeout, svc), "action": "restarted"}


def restart(
    port: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    service: ServiceCtl | None = None,
) -> dict[str, Any]:
    svc = _service(service)
    run = find_running()
    if run is not None and port in (None, run["port"]):
        return _restart_running(run, timeout, svc)
    keep = run["port"] if run else None
    stop(timeout, svc)
    out = start(port if port is not None else keep, timeout, svc)
    out["action"] = "restarted" if run else out["action"]
    return out


def ensure_daemon_running(
    timeout: float = DEFAULT_TIMEOUT_S,
    *,
    port: int | None = None,
    service: ServiceCtl | None = None,
) -> dict[str, Any]:
    """Return info for a running, current-version daemon, starting or
    restarting it if needed. Silent; raises ``DaemonError`` when it cannot.

    The stdio connector calls this before forwarding. Cheap when healthy: one
    file read and one loopback GET.
    """
    return start(port=port, timeout=timeout, service=service)


# ---------------------------------------------------------------------------
# install / uninstall / tokens
# ---------------------------------------------------------------------------


def install(
    port: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    service: ServiceCtl | None = None,
) -> dict[str, Any]:
    svc = _service(service)
    if not svc.supported:
        from mcp_server.daemon_service import ServiceUnsupportedError

        raise ServiceUnsupportedError(
            "launchd agents exist only on macOS. Use `codevira daemon start` "
            "to run the daemon in the background on this system."
        )
    get_or_create_token()
    run = find_running()
    if port is None:
        port = run["port"] if run else DEFAULT_PORT
    if run is not None:
        stop(timeout, svc)  # launchd must own the process, not us
    if port != 0 and not egress.loopback_port_free(port):
        raise _port_in_use_error(port)
    try:
        plist = svc.install(port)
    except ServiceError as exc:
        raise DaemonError(str(exc)) from exc
    up = _wait_healthy(timeout)
    return {
        "plist": str(plist),
        "port": port,
        "running": up is not None,
        "pid": up["pid"] if up else None,
    }


def uninstall(service: ServiceCtl | None = None) -> bool:
    svc = _service(service)
    try:
        removed = svc.uninstall()
    except ServiceError as exc:
        raise DaemonError(str(exc)) from exc
    if removed and not svc.supervises:
        stop(service=svc)  # launchd stops it when unloaded; a logon task does not
    return removed


def token() -> str:
    return get_or_create_token()


def rotate_token(
    timeout: float = DEFAULT_TIMEOUT_S, service: ServiceCtl | None = None
) -> dict[str, Any]:
    """Write a fresh token. A running daemon picks it up live (it re-reads the
    file); one that cannot (older build) is restarted so the old token dies.
    """
    from mcp_server.storage.atomic import atomic_write_text

    daemon_dir().mkdir(parents=True, exist_ok=True)
    new = secrets.token_urlsafe(32)
    atomic_write_text(token_path(), new + "\n", mode=0o600)
    run = find_running()
    restarted = False
    if run is not None and not run.get("token_reload"):
        _restart_running(run, timeout, _service(service))
        restarted = True
    return {"token": new, "daemon_running": run is not None, "restarted": restarted}
