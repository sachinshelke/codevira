"""
daemon_service.py — starting the shared daemon without being asked.

macOS: a launchd agent that keeps it alive. Windows: a per-user scheduled
task that runs ``daemon supervise`` at sign-in (no administrator rights). Task
Scheduler only starts it; the supervisor restarts a daemon that crashes.

Label ``com.codevira.daemon`` (distinct from the older ``codevira serve``
agent in ``launchd.py``, which this never touches). The agent runs
``<this python> -m mcp_server daemon run --port N`` at login (RunAtLoad) and
restarts it if it crashes (KeepAlive on unsuccessful exit, throttled).

``KeepAlive`` is ``{SuccessfulExit: false}`` on purpose: a crash or SIGKILL is
resurrected, but a clean exit (SIGTERM from ``codevira daemon stop`` or the
user) is not, so "stop" means stopped.

Everything that touches the real system is injectable so tests never load
anything into the user's launchd: the plist path, the ``launchctl`` runner and
the platform. ``ServiceCtl()`` with no arguments is the real thing.
"""

from __future__ import annotations

import contextlib
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape

LABEL = "com.codevira.daemon"
#: Overrides for the launchd label and the LaunchAgents folder. launchd labels
#: are global to the user session, so anything that is not the real install
#: (the test suite, a second checkout) must use its own label and folder, or it
#: will bootstrap / kickstart / bootout the user's real daemon.
LABEL_ENV = "CODEVIRA_DAEMON_LABEL"
AGENTS_DIR_ENV = "CODEVIRA_LAUNCH_AGENTS_DIR"
#: The Task Scheduler program, overridable for the same reason.
SCHTASKS_ENV = "CODEVIRA_SCHTASKS"
THROTTLE_S = 10


def label() -> str:
    """The launchd label in use: ``CODEVIRA_DAEMON_LABEL`` or the real one."""
    return os.environ.get(LABEL_ENV, "").strip() or LABEL


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


class ServiceUnsupportedError(RuntimeError):
    """Raised on platforms that have no launchd."""


class ServiceError(RuntimeError):
    """launchctl refused an operation; the message carries its output."""


def default_runner(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    encoding = "utf-8"
    if argv[0] == "schtasks":
        argv = [os.environ.get(SCHTASKS_ENV) or "schtasks", *argv[1:]]
        if sys.platform == "win32":
            encoding = "oem"  # what Windows console programs print in
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding=encoding,
        errors="replace",
        timeout=30,
    )


def default_plist_path() -> Path:
    """The file that defines the service: its presence means "installed"."""
    override = os.environ.get(AGENTS_DIR_ENV, "").strip()
    if sys.platform == "win32":
        from mcp_server.paths import get_global_home

        base = Path(override) if override else get_global_home() / "daemon"
        return base / f"{label()}.task.xml"
    base = Path(override) if override else Path.home() / "Library" / "LaunchAgents"
    return base / f"{label()}.plist"


def _task_user() -> str:
    name = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    return f"{domain}\\{name}" if domain else name


def task_name() -> str:
    """Per user: task names are shared by everyone on the machine."""
    return f"{label()}.{os.environ.get('USERNAME', 'user')}"


def build_task_xml(port: int) -> str:
    """The scheduled task definition. Pure (no I/O) so tests can assert on it."""
    from mcp_server.paths import get_global_home

    windowless = Path(sys.executable).with_name("pythonw.exe")
    python = windowless if windowless.is_file() else Path(sys.executable)
    user = escape(_task_user())
    command = escape(f'"{python}"')
    # supervise, not start: Task Scheduler does not restart a crashed program,
    # so the task runs the supervisor that does (daemon_supervisor.py).
    arguments = escape(f"-m mcp_server daemon supervise --port {port}")
    folder = escape(str(get_global_home()))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Starts the codevira shared daemon at sign-in.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command}</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{folder}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def log_path() -> Path:
    from mcp_server.paths import get_global_home

    return get_global_home() / "logs" / "daemon.log"


def build_plist(port: int) -> dict[str, Any]:
    """The launchd definition. Pure (no I/O) so tests can assert on it."""
    env: dict[str, str] = {}
    for key in ("CODEVIRA_HOME", "PATH"):
        value = os.environ.get(key, "").strip()
        if value:
            env[key] = value
    log = str(log_path())
    plist: dict[str, Any] = {
        "Label": label(),
        "ProgramArguments": [
            sys.executable,
            "-m",
            "mcp_server",
            "daemon",
            "run",
            "--port",
            str(port),
        ],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": THROTTLE_S,
        "ProcessType": "Background",
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if env:
        plist["EnvironmentVariables"] = env
    return plist


class ServiceCtl:
    def __init__(
        self,
        *,
        plist: Path | None = None,
        runner: Runner | None = None,
        platform: str | None = None,
        uid: int | None = None,
    ) -> None:
        self.plist = plist or default_plist_path()
        self._run = runner or default_runner
        self._platform = platform or sys.platform
        self._uid = (
            uid if uid is not None else (os.getuid() if hasattr(os, "getuid") else 0)
        )

    @property
    def supported(self) -> bool:
        return self._platform in ("darwin", "win32")

    @property
    def supervises(self) -> bool:
        """Whether the service owns the daemon process (launchd does)."""
        return self._platform == "darwin"

    @property
    def kind(self) -> str:
        return "logon task" if self._platform == "win32" else "launchd agent"

    def _require(self) -> None:
        if not self.supported:
            raise ServiceUnsupportedError(
                "launchd agents exist only on macOS. Run `codevira daemon start` "
                "instead (or start it from your OS's own login/service manager: "
                "`codevira daemon run` is the foreground command)."
            )

    @property
    def _domain(self) -> str:
        return f"gui/{self._uid}"

    @property
    def _target(self) -> str:
        return f"{self._domain}/{label()}"

    def installed(self) -> bool:
        return self.supported and self.plist.is_file()

    def loaded(self) -> bool:
        if not self.supported:
            return False
        if self._platform == "win32":
            argv = ["schtasks", "/Query", "/TN", task_name()]
        else:
            argv = ["launchctl", "print", self._target]
        try:
            return self._run(argv).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _ctl(
        self, *args: str, check: bool = True
    ) -> "subprocess.CompletedProcess[str]":
        try:
            res = self._run(["launchctl", *args])
        except (OSError, subprocess.SubprocessError) as exc:
            raise ServiceError(f"launchctl {args[0]} could not run: {exc}") from exc
        if check and res.returncode != 0:
            raise ServiceError(
                f"launchctl {args[0]} failed ({res.returncode}): "
                f"{(res.stderr or res.stdout or '').strip()}"
            )
        return res

    def _schtasks(
        self, *args: str, check: bool = True
    ) -> "subprocess.CompletedProcess[str]":
        try:
            res = self._run(["schtasks", *args])
        except (OSError, subprocess.SubprocessError) as exc:
            raise ServiceError(f"schtasks {args[0]} could not run: {exc}") from exc
        if check and res.returncode != 0:
            raise ServiceError(
                f"schtasks {args[0]} failed ({res.returncode}): "
                f"{(res.stderr or res.stdout or '').strip()}"
            )
        return res

    def _install_task(self, port: int) -> Path:
        from mcp_server.storage.atomic import atomic_write_bytes

        self.plist.parent.mkdir(parents=True, exist_ok=True)
        # schtasks reads the definition as UTF-16.
        atomic_write_bytes(self.plist, build_task_xml(port).encode("utf-16"))
        try:
            self._schtasks("/Create", "/TN", task_name(), "/XML", str(self.plist), "/F")
        except ServiceError:
            with contextlib.suppress(OSError):
                self.plist.unlink()  # nothing was registered
            raise
        self._schtasks("/Run", "/TN", task_name())
        return self.plist

    def _uninstall_task(self) -> bool:
        was = self.plist.is_file() or self.loaded()
        if not was:
            return False
        res = self._schtasks("/Delete", "/TN", task_name(), "/F", check=False)
        if res.returncode != 0 and self.loaded():
            raise ServiceError(
                f"schtasks /Delete failed ({res.returncode}): "
                f"{(res.stderr or res.stdout or '').strip()}"
            )
        with contextlib.suppress(OSError):
            self.plist.unlink()
        return True

    def bootstrap(self) -> None:
        self._require()
        self._ctl("bootstrap", self._domain, str(self.plist))

    def bootout(self) -> None:
        """Unload the agent (launchd sends SIGTERM). Not-loaded is not an error."""
        self._require()
        self._ctl("bootout", self._target, check=False)

    def kickstart(self) -> None:
        """Restart the running agent in place (``-k`` kills it first)."""
        self._require()
        self._ctl("kickstart", "-k", self._target)

    def install(self, port: int) -> Path:
        from mcp_server.storage.atomic import atomic_write_bytes

        self._require()
        log_path().parent.mkdir(parents=True, exist_ok=True)
        if self._platform == "win32":
            return self._install_task(port)
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.plist, plistlib.dumps(build_plist(port)), mode=0o644)
        self.bootout()  # replace a previously loaded definition
        self.bootstrap()
        return self.plist

    def uninstall(self) -> bool:
        """Unload and delete the definition. False if it was not installed."""
        self._require()
        if self._platform == "win32":
            return self._uninstall_task()
        was = self.plist.is_file()
        self.bootout()
        with contextlib.suppress(OSError):
            self.plist.unlink()
        return was
