"""
daemon_supervisor.py — keeping the shared daemon alive on Windows.

On macOS launchd restarts a daemon that crashed (``KeepAlive`` on an
unsuccessful exit). Windows' Task Scheduler only starts programs, so the logon
task runs ``codevira daemon supervise``, which does the same job:

* the daemon exits and nobody asked it to stop (a crash, a kill, an upgrade
  restart, ``codevira daemon restart``) → start it again;
* ``codevira daemon stop`` / ``uninstall`` left the stop marker → stop too.

Exit code 0 alone cannot tell "stop" from "restart": both ask the daemon to
exit cleanly. The marker can, and it also covers a stop that had to kill.

A daemon started under a supervisor (``CODEVIRA_DAEMON_SUPERVISED=1``) does
not start its own replacement after an upgrade; it exits with
``EXIT_RESTART`` and the supervisor starts the new code.

Bounded (P5): after ``MAX_EXITS`` unplanned exits within ``WINDOW_S`` the
supervisor gives up and says so in the daemon log, instead of restarting a
daemon that dies at once forever. ``codevira daemon start`` still works then.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from mcp_server.daemon import daemon_dir
from mcp_server.daemon_service import log_path

#: Set for daemons a supervisor started; see run_daemon's upgrade path.
SUPERVISED_ENV = "CODEVIRA_DAEMON_SUPERVISED"
#: "Start me again": an upgraded supervised daemon (as launchd's agent uses).
EXIT_RESTART = 75
#: Wait after a crash before starting again (launchd's ThrottleInterval).
RESTART_DELAY_S = 10.0
MAX_EXITS = 10
WINDOW_S = 600.0

#: Returns a function that blocks until that daemon exits and gives its exit
#: code (None when it is not our child and the code cannot be known).
Launch = Callable[[int], Callable[[], "int | None"]]


def stop_marker_path() -> Path:
    return daemon_dir() / "stop-requested"


def _supervisor_info_path() -> Path:
    return daemon_dir() / "supervisor.json"


def request_stop() -> None:
    """Tell a running supervisor not to start the daemon again."""
    path = stop_marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()), encoding="utf-8")


def _take_stop_request() -> bool:
    try:
        stop_marker_path().unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return stop_marker_path().exists()


def supervisor_pid() -> int | None:
    """The pid of the supervisor watching this home's daemon, if one runs."""
    from mcp_server import _procs

    try:
        pid = json.loads(_supervisor_info_path().read_text(encoding="utf-8"))["pid"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(pid, int) or pid <= 0:
        return None
    return pid if pid == os.getpid() or _procs.pid_alive(pid) else None


def _note(message: str) -> None:
    """One timestamped line in the daemon log (a logon task has no console)."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with contextlib.suppress(OSError):
        log = log_path()
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as out:
            out.write(f"{stamp} supervisor: {message}\n")


def _launch(port: int) -> Callable[[], int | None]:
    from mcp_server import daemon_lifecycle as lc

    info = lc.start(port=port, timeout=60)
    pid = info["pid"]
    child = lc._children.get(pid)
    if child is not None:
        return child.wait

    def wait_for_exit() -> None:  # started by someone else: watch, no exit code
        while lc.pid_alive(pid):
            time.sleep(2.0)

    return wait_for_exit


def supervise(
    port: int,
    *,
    launch: Launch | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    delay: float = RESTART_DELAY_S,
    max_exits: int = MAX_EXITS,
    window: float = WINDOW_S,
) -> int:
    """Run the daemon until it is stopped on purpose. 0 = stopped, 1 = gave up."""
    from mcp_server.daemon_lifecycle import DaemonError

    launch = launch or _launch
    os.environ[SUPERVISED_ENV] = "1"  # inherited by every daemon started below
    _take_stop_request()  # a marker from before this supervisor is not for it
    info = _supervisor_info_path()
    info.parent.mkdir(parents=True, exist_ok=True)
    info.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    exits: deque[float] = deque()
    _note(f"watching the daemon (pid {os.getpid()})")
    try:
        while True:
            try:
                wait = launch(port)
            except DaemonError as exc:
                code: int | None = None
                _note(f"could not start the daemon: {exc}")
            else:
                code = wait()
            if _take_stop_request():
                _note("stop requested; not starting the daemon again")
                return 0
            now = clock()
            exits.append(now)
            while exits and now - exits[0] > window:
                exits.popleft()
            if len(exits) >= max_exits:
                _note(
                    f"the daemon exited {len(exits)} times in {window:g}s; giving "
                    f"up. Read this log, then run `codevira daemon start`."
                )
                return 1
            if code in (0, EXIT_RESTART):
                _note(f"daemon exited (code {code}) to restart; starting it again")
                continue
            _note(
                f"daemon stopped unexpectedly (code {code}); restarting in {delay:g}s"
            )
            sleep(delay)
            if _take_stop_request():
                _note("stop requested; not starting the daemon again")
                return 0
    finally:
        with contextlib.suppress(OSError):
            if supervisor_pid() == os.getpid():
                info.unlink()
