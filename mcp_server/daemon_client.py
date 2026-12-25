"""daemon_client.py — what a CLIENT of the shared daemon needs to know.

Where the daemon listens, the bearer token to present, and "make sure it is
up". Kept separate from ``daemon.py`` (the server) so a thin client such as
``codevira connect`` imports almost nothing.

``ensure_running`` is an adapter: it prefers the daemon module's own
``ensure_daemon_running()`` when that exists, and otherwise falls back to a
``/health`` probe plus a detached ``codevira daemon run``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from mcp_server import _procs

DEFAULT_PORT = 7117
HOST = "127.0.0.1"


def _daemon_dir() -> Path:
    # Resolved at call time from CODEVIRA_HOME / HOME, never at import.
    from mcp_server.paths import get_global_home

    return get_global_home() / "daemon"


def daemon_port() -> int:
    """Port from ``daemon.json`` if a daemon has written one, else the default."""
    try:
        info = json.loads((_daemon_dir() / "daemon.json").read_text(encoding="utf-8"))
        port = int(info["port"])
        if 0 < port < 65536:
            return port
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return DEFAULT_PORT


def daemon_url() -> str:
    """The MCP endpoint. ``/mcp`` exactly: ``/mcp/`` answers 307."""
    return f"http://{HOST}:{daemon_port()}/mcp"


def read_token(*, create: bool = False) -> str | None:
    """The bearer token, or None when absent. ``create`` mints one if missing."""
    if create:
        from mcp_server.daemon import get_or_create_token

        return get_or_create_token()
    try:
        tok = (_daemon_dir() / "token").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return tok or None


def is_healthy(timeout: float = 1.5) -> bool:
    from mcp_server.egress import LoopbackError, open_loopback

    try:
        with open_loopback(
            f"http://{HOST}:{daemon_port()}/health", timeout=timeout
        ) as r:
            return bool(r.status == 200)
    except LoopbackError:
        return False


def ensure_running(wait_s: float = 20.0) -> bool:
    """True when a daemon is answering ``/health`` (starting one if needed)."""
    try:
        from mcp_server import daemon as _d

        fn = getattr(_d, "ensure_daemon_running", None)
        if callable(fn):
            return bool(fn())
    except Exception:
        pass
    if is_healthy():
        return True
    if os.environ.get("CODEVIRA_DAEMON_NO_AUTOSTART"):
        return False
    env = dict(os.environ)
    try:
        subprocess.Popen(
            [_procs.python_executable(env), "-m", "mcp_server", "daemon", "run"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **_procs.detached_popen_kwargs(),
        )
    except OSError:
        return False
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if is_healthy():
            return True
        time.sleep(0.2)
    return False
