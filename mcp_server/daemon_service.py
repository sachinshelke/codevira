"""
daemon_service.py — the macOS launchd agent that keeps the shared daemon alive.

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

LABEL = "com.codevira.daemon"
#: Overrides for the launchd label and the LaunchAgents folder. launchd labels
#: are global to the user session, so anything that is not the real install
#: (the test suite, a second checkout) must use its own label and folder, or it
#: will bootstrap / kickstart / bootout the user's real daemon.
LABEL_ENV = "CODEVIRA_DAEMON_LABEL"
AGENTS_DIR_ENV = "CODEVIRA_LAUNCH_AGENTS_DIR"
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
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def default_plist_path() -> Path:
    override = os.environ.get(AGENTS_DIR_ENV, "").strip()
    base = Path(override) if override else Path.home() / "Library" / "LaunchAgents"
    return base / f"{label()}.plist"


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
        return self._platform == "darwin"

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
        try:
            return self._run(["launchctl", "print", self._target]).returncode == 0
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
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.plist, plistlib.dumps(build_plist(port)), mode=0o644)
        self.bootout()  # replace a previously loaded definition
        self.bootstrap()
        return self.plist

    def uninstall(self) -> bool:
        """Unload and delete the plist. False if it was not installed."""
        self._require()
        was = self.plist.is_file()
        self.bootout()
        with contextlib.suppress(OSError):
            self.plist.unlink()
        return was
