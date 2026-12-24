"""
daemon.py — ONE long-running codevira process serving every agent and project.

stdio spawns one codevira process per agent per project (a few hundred MB of
RAM and a watcher each). The daemon is a single localhost process that any
number of agents connect to; each REQUEST says which project it is about, so
its memory lands in the right place.

    codevira daemon run [--port 7117]

Endpoints (127.0.0.1 only):
    POST /mcp      MCP Streamable HTTP, stateless (no session to lose)
    GET  /health   {status, version, pid, uptime_s, bound_projects} — no secrets

Security (all three must pass before an MCP request reaches a tool):
    1. Host   — only 127.0.0.1 / localhost / [::1] with OUR port, else 403.
                Defeats DNS rebinding: a page on evil.com that resolves to
                127.0.0.1 still sends ``Host: evil.com``.
    2. Origin — if present, must be a localhost origin, else 403. Browsers
                always send it on cross-site requests.
    3. Bearer — ``Authorization: Bearer <token>`` from
                ``~/.codevira/daemon/token`` (0600), constant-time compare,
                else 401.

Project binding (per request, never per connection — the MCP spec is removing
sessions and deprecating roots, so nothing may depend on either):
    header ``X-Codevira-Project: /abs/path``  (primary)
    query  ``?project=/abs/path``             (fallback, for URL-only clients)
Optional per-request headers: ``X-Codevira-Session`` (session id) and
``X-Codevira-IDE`` (tool name recorded in provenance; stdio uses the
``CODEVIRA_IDE`` env var instead).
A request with neither is UNBOUND: every tool answers ``project_not_bound``
and nothing is read or written. The daemon never falls back to its own cwd.

Lifecycle (launchd, start/stop, client config) is deliberately not here.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from urllib.parse import parse_qs, urlsplit

from mcp_server import _procs

logger = logging.getLogger("codevira.daemon")

DEFAULT_PORT = 7117
BIND_HOST = "127.0.0.1"
PROJECT_HEADER = "x-codevira-project"
SESSION_HEADER = "x-codevira-session"
IDE_HEADER = "x-codevira-ide"
IDLE_ENV = "CODEVIRA_DAEMON_WATCHER_IDLE_S"
DEFAULT_WATCHER_IDLE_S = 900.0
#: How often an un-watchable project (not opted in, watcher disabled) is
#: re-checked, so a later ``codevira init`` is noticed without a restart.
_RECHECK_S = 30.0

_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


# ---------------------------------------------------------------------------
# Files: token + daemon.json
# ---------------------------------------------------------------------------


def daemon_dir() -> Path:
    from mcp_server.paths import get_global_home

    return get_global_home() / "daemon"


def token_path() -> Path:
    return daemon_dir() / "token"


def info_path() -> Path:
    return daemon_dir() / "daemon.json"


def get_or_create_token() -> str:
    """Return the bearer token, creating it (0600) if missing or empty.

    The directory is 0700 and the file is written atomically with mode 0600
    from the first byte, so the secret is never readable by another user, not
    even briefly. An existing file with looser permissions is tightened.
    """
    from mcp_server.storage.atomic import atomic_write_text

    d = daemon_dir()
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    path = token_path()
    with contextlib.suppress(OSError):
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
            return existing
    token = secrets.token_urlsafe(32)
    atomic_write_text(path, token + "\n", mode=0o600)
    return token


class TokenFileWatcher:
    """Re-reads the token file only when it changed on disk.

    Called on every authenticated request, so the common path is one ``stat``.
    A missing or unreadable file yields ``None`` (the caller keeps the token
    it already has): deleting the file must never lock a running daemon's own
    clients out, nor let anyone in.
    """

    def __init__(self, current: str) -> None:
        self._current = current
        self._sig = self._signature()

    @staticmethod
    def _signature() -> tuple[int, int, int] | None:
        try:
            st = token_path().stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def __call__(self) -> str | None:
        sig = self._signature()
        if sig is not None and sig != self._sig:
            try:
                text = token_path().read_text(encoding="utf-8").strip()
            except OSError:
                return self._current
            if text:
                self._current = text
                self._sig = sig
        return self._current


def write_info(port: int, started_at: str) -> None:
    from mcp_server import __version__
    from mcp_server.storage.atomic import atomic_write_text

    info = {
        "pid": os.getpid(),
        "port": port,
        "host": BIND_HOST,
        "version": __version__,
        "started_at": started_at,
    }
    daemon_dir().mkdir(parents=True, exist_ok=True)
    atomic_write_text(info_path(), json.dumps(info, indent=2) + "\n", mode=0o600)


def remove_info() -> None:
    """Delete daemon.json, but only if it is still ours (a newer daemon may own it)."""
    with contextlib.suppress(Exception):
        path = info_path()
        if json.loads(path.read_text(encoding="utf-8")).get("pid") == os.getpid():
            path.unlink()


# ---------------------------------------------------------------------------
# Per-project runtime: lazy startup tasks + watcher with idle stop
# ---------------------------------------------------------------------------


@dataclass
class _ProjectState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    started: bool = False
    watcher: Any = None
    last_seen: float = field(default_factory=time.monotonic)
    inflight: int = 0
    next_watcher_check: float = 0.0


class ProjectRegistry:
    """Everything the daemon keeps per project.

    * lazy startup tasks (what ``server.main`` does once at stdio startup) run
      ONCE per project, under that project's lock, before its first tool call;
    * a file watcher starts on the project's first request and stops after
      ``idle_s`` without one (and starts again on the next request), so a
      machine with 40 projects does not hold 40 fsevents observers forever.
    """

    def __init__(self, idle_s: float | None = None, *, watchers: bool = True) -> None:
        if idle_s is None:
            try:
                idle_s = float(os.environ.get(IDLE_ENV, DEFAULT_WATCHER_IDLE_S))
            except ValueError:
                idle_s = DEFAULT_WATCHER_IDLE_S
        self.idle_s = idle_s
        self._watchers_enabled = watchers
        self._guard = threading.Lock()
        self._projects: dict[Path, _ProjectState] = {}

    # -- introspection ------------------------------------------------------

    def count(self) -> int:
        with self._guard:
            return len(self._projects)

    def watcher_running(self, root: Path) -> bool:
        with self._guard:
            st = self._projects.get(root)
        return st is not None and st.watcher is not None

    def startup_ran(self, root: Path) -> bool:
        with self._guard:
            st = self._projects.get(root)
        return st is not None and st.started

    # -- request lifecycle --------------------------------------------------

    def _state(self, root: Path) -> _ProjectState:
        with self._guard:
            st = self._projects.get(root)
            if st is None:
                st = self._projects[root] = _ProjectState()
            st.inflight += 1
            st.last_seen = time.monotonic()
            return st

    def release(self, root: Path) -> None:
        with self._guard:
            st = self._projects.get(root)
            if st is not None:
                st.inflight = max(0, st.inflight - 1)
                st.last_seen = time.monotonic()

    async def begin(self, root: Path) -> None:
        """Mark a request in flight and make sure the project is started."""
        st = self._state(root)
        if st.started and (
            st.watcher is not None or time.monotonic() < st.next_watcher_check
        ):
            return  # hot path: no thread hop
        try:
            await asyncio.to_thread(self.ensure_sync, root)
        except Exception as exc:  # noqa: BLE001 — never fail a request over this
            logger.warning("project startup for %s failed: %s", root, exc)

    def ensure_sync(self, root: Path) -> None:
        """Run the once-per-project startup, then (re)start the watcher."""
        from mcp_server.paths import bound_project

        with self._guard:
            st = self._projects.setdefault(root, _ProjectState())
        with st.lock, bound_project(root):
            if not st.started:
                st.started = True  # set first: a failure must not retry per request
                try:
                    self._startup(root)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("startup tasks for %s failed: %s", root, exc)
            if st.watcher is None and self._watchers_enabled:
                st.watcher = self._start_watcher(root)
                if st.watcher is None:
                    st.next_watcher_check = time.monotonic() + _RECHECK_S

    # -- the once-per-project tasks (mirrors server.main) -------------------

    def _startup(self, root: Path) -> None:
        from mcp_server.paths import is_invalid_project_root, project_root_exists

        # Never create state for a folder that is gone or is $HOME / `/`: the
        # request itself will be refused by the dispatcher's gates.
        if is_invalid_project_root(root) is not None or not project_root_exists(root):
            return
        try:
            from mcp_server.migrate import (
                detect_migration_needed,
                migrate_to_centralized,
            )

            if detect_migration_needed(root):
                migrate_to_centralized(root)
        except Exception as exc:  # noqa: BLE001
            logger.warning("storage migration for %s skipped: %s", root, exc)
        try:
            from mcp_server.migrate import run_startup_migrations

            run_startup_migrations()
        except Exception as exc:  # noqa: BLE001
            logger.warning("startup self-heal for %s skipped: %s", root, exc)
        try:
            # Background thread with this project bound; throttled per project.
            from mcp_server.worktree_registry import start_background_gc

            start_background_gc(root)
        except Exception as exc:  # noqa: BLE001
            logger.debug("worktree cache GC for %s not started: %s", root, exc)
        try:
            from mcp_server.opt_in import project_folder_gate

            project_folder_gate("get_session_context")
        except Exception:  # noqa: BLE001
            pass
        try:
            from mcp_server.global_sync import register_current_project

            register_current_project()
        except Exception as exc:  # noqa: BLE001
            logger.warning("project registration for %s skipped: %s", root, exc)
        try:
            from mcp_server.log_retention import enforce_retention

            enforce_retention()
        except Exception as exc:  # noqa: BLE001
            logger.warning("log retention for %s skipped: %s", root, exc)
        if self._watcher_allowed() and os.environ.get("CODEVIRA_NO_GIT_SCAN") != "1":
            from mcp_server.paths import with_current_project
            from mcp_server.server import run_startup_git_fix_scan

            threading.Thread(
                target=with_current_project(run_startup_git_fix_scan),
                name="codevira-startup-git-scan",
                daemon=True,
            ).start()

    @staticmethod
    def _watcher_allowed() -> bool:
        """Same gates as stdio startup: valid, existing, opted-in project."""
        try:
            from mcp_server.opt_in import activation_allowed
            from mcp_server.paths import (
                get_project_root,
                is_invalid_project_root,
                project_root_exists,
            )

            root = get_project_root()
            return (
                is_invalid_project_root(root) is None
                and project_root_exists(root)
                and activation_allowed()
            )
        except Exception:  # noqa: BLE001 — fail CLOSED: no proof, no background work
            return False

    def _start_watcher(self, root: Path) -> Any:
        if os.environ.get("CODEVIRA_NO_WATCHER", "0") == "1":
            return None
        if not self._watcher_allowed():
            return None
        try:
            from indexer.index_codebase import start_background_watcher

            return start_background_watcher(quiet=True)
        except Exception as exc:  # noqa: BLE001 — best effort, like stdio
            logger.warning("watcher for %s not started: %s", root, exc)
            return None

    # -- idle reaping ---------------------------------------------------------

    def reap_idle(self, now: float | None = None) -> list[Path]:
        """Stop the watcher of every project idle for ``idle_s``. Returns them."""
        from indexer.index_codebase import stop_background_watcher

        now = time.monotonic() if now is None else now
        victims: list[tuple[Path, _ProjectState]] = []
        with self._guard:
            for root, st in self._projects.items():
                if (
                    st.watcher is not None
                    and st.inflight == 0
                    and now - st.last_seen >= self.idle_s
                ):
                    victims.append((root, st))
        stopped: list[Path] = []
        for root, st in victims:
            with st.lock:
                watcher, st.watcher = st.watcher, None
                st.next_watcher_check = 0.0  # restart on the next request
            stop_background_watcher(watcher)
            stopped.append(root)
            logger.info("stopped idle watcher for %s", root)
        return stopped

    def stop_all(self) -> None:
        from indexer.index_codebase import stop_background_watcher

        with self._guard:
            states = list(self._projects.values())
        for st in states:
            with st.lock:
                watcher, st.watcher = st.watcher, None
            stop_background_watcher(watcher)


# ---------------------------------------------------------------------------
# ASGI guard: Host / Origin / Bearer / project binding
# ---------------------------------------------------------------------------


async def _respond(
    send: Any,
    status: int,
    body: dict[str, Any],
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                *(headers or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def _header(scope: dict[str, Any], name: bytes) -> str | None:
    for k, v in scope.get("headers", ()):
        if k.lower() == name:
            try:
                return v.decode("utf-8")
            except UnicodeDecodeError:
                return v.decode("latin-1")
    return None


def _origin_is_local(origin: str) -> bool:
    try:
        parts = urlsplit(origin)
        return parts.scheme in ("http", "https") and (
            (parts.hostname or "").lower() in _LOCAL_HOSTNAMES
        )
    except ValueError:
        return False


def requested_project(scope: dict[str, Any]) -> str | None:
    """The raw project string a request carries: header first, then ?project=."""
    raw = _header(scope, PROJECT_HEADER.encode())
    if raw is not None and raw.strip():
        return raw
    query = parse_qs(scope.get("query_string", b"").decode("utf-8", "replace"))
    values = query.get("project")
    return values[0] if values else None


class DaemonGuard:
    """Pure-ASGI front door. Pure ASGI (not BaseHTTPMiddleware) on purpose: it
    must not buffer the SSE stream, and the project ContextVar it sets has to
    reach the tasks the MCP SDK spawns for the request."""

    def __init__(
        self,
        app: Any,
        *,
        token: str,
        port: int,
        registry: ProjectRegistry,
        token_source: Callable[[], str | None] | None = None,
    ) -> None:
        self.app = app
        self._token = token.encode()
        # When given, polled per request (a cheap stat) so `rotate-token`
        # takes effect without restarting the daemon.
        self._token_source = token_source
        self._hosts = frozenset(
            {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        )
        self.registry = registry

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # WebSocket etc.: not part of this server.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return

        host = (_header(scope, b"host") or "").lower()
        if host not in self._hosts:
            await _respond(
                send,
                403,
                {"error": "forbidden_host", "hint": "Use http://127.0.0.1:<port>."},
            )
            return
        origin = _header(scope, b"origin")
        if origin is not None and not _origin_is_local(origin):
            await _respond(send, 403, {"error": "forbidden_origin"})
            return

        path = scope.get("path", "")
        if path == "/health":
            await self.app(scope, receive, send)
            return

        auth = _header(scope, b"authorization") or ""
        scheme, _, presented = auth.partition(" ")
        if self._token_source is not None:
            fresh = self._token_source()
            if fresh:
                self._token = fresh.encode()
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            presented.strip().encode(), self._token
        ):
            await _respond(
                send,
                401,
                {
                    "error": "unauthorized",
                    "hint": "Send `Authorization: Bearer <token>` "
                    "(token: ~/.codevira/daemon/token).",
                },
                [(b"www-authenticate", b"Bearer")],
            )
            return

        if not (path == "/mcp" or path.startswith("/mcp/")):
            await self.app(scope, receive, send)
            return

        from mcp_server.paths import (
            bound_ide,
            bound_project,
            bound_session,
            resolve_request_project,
        )

        root, problem = resolve_request_project(requested_project(scope))
        # Optional: lets each agent keep its own session id on a shared
        # daemon. Absent or unusable -> the existing fallback applies.
        session = _header(scope, SESSION_HEADER.encode())
        # Optional: names the AI tool in each record's provenance (origin.ide).
        # One process serves every tool, so its env cannot say which one.
        ide = _header(scope, IDE_HEADER.encode())
        with bound_session(session), bound_ide(ide):
            if root is None:
                with bound_project(None, problem):
                    await self.app(scope, receive, send)
                return
            try:
                await self.registry.begin(root)
                with bound_project(root):
                    await self.app(scope, receive, send)
            finally:
                self.registry.release(root)


# ---------------------------------------------------------------------------
# App factory + runner
# ---------------------------------------------------------------------------


class _MCPEndpoint:
    """ASGI endpoint for /mcp. A class (not a function) so Starlette treats it
    as a raw ASGI app instead of a request/response handler."""

    def __init__(self, manager: Any) -> None:
        self._manager = manager

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self._manager.handle_request(scope, receive, send)


def create_app(
    *,
    port: int,
    token: str,
    registry: ProjectRegistry | None = None,
    token_source: Callable[[], str | None] | None = None,
    on_shutdown: Callable[[], None] | None = None,
) -> DaemonGuard:
    """Build the daemon ASGI app (Host/Origin/Bearer guard around Starlette).

    ``on_shutdown`` is what an authenticated ``POST /shutdown`` calls. Windows
    cannot signal a background process to stop, so this is how ``daemon stop``
    lets it exit by itself and write what it has buffered.
    """
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    import mcp_server.server as server_mod
    from mcp_server import __version__
    from mcp_server.paths import enable_daemon_mode

    enable_daemon_mode()
    # The roots-binding hook pins ONE process-global project; harmless to leave
    # on for stdio, fatal for a shared server (same reason http_server sets it).
    server_mod._is_http_transport = True

    registry = registry or ProjectRegistry()
    manager = StreamableHTTPSessionManager(
        app=server_mod.server, stateless=True, json_response=False
    )
    started = time.monotonic()

    async def health(_req: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "server": "codevira-daemon",
                "version": __version__,
                "pid": os.getpid(),
                "uptime_s": round(time.monotonic() - started, 1),
                "bound_projects": registry.count(),
                # Tells `rotate-token` this daemon re-reads the token file, so
                # no restart is needed (older daemons lack the key).
                "token_reload": token_source is not None,
            }
        )

    async def shutdown(_req: Request) -> JSONResponse:
        if on_shutdown is None:
            return JSONResponse({"error": "shutdown_unavailable"}, status_code=503)
        on_shutdown()
        return JSONResponse({"status": "stopping"})

    async def _reaper() -> None:
        interval = min(max(registry.idle_s / 4, 0.05), 30.0)
        while True:
            await asyncio.sleep(interval)
            try:
                await asyncio.to_thread(registry.reap_idle)
            except Exception as exc:  # noqa: BLE001
                logger.warning("idle reaper: %s", exc)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        reaper = asyncio.create_task(_reaper())
        try:
            async with manager.run():
                yield
        finally:
            reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reaper
            await asyncio.to_thread(registry.stop_all)

    starlette_app = Starlette(
        routes=[
            Route("/health", endpoint=health, methods=["GET"]),
            Route("/shutdown", endpoint=shutdown, methods=["POST"]),
            Route(
                "/mcp",
                endpoint=_MCPEndpoint(manager),
                methods=["GET", "POST", "DELETE"],
            ),
        ],
        lifespan=lifespan,
    )
    return DaemonGuard(
        starlette_app,
        token=token,
        port=port,
        registry=registry,
        token_source=token_source,
    )


# ---------------------------------------------------------------------------
# Upgrade: an HTTP client never asks the daemon for its version, so after
# `pipx upgrade codevira` the old code would keep serving until a reboot.
# The daemon watches its own package file and re-executes itself when it
# changes, after the server has shut down gracefully (in-flight requests
# finish, watchers stop).
# ---------------------------------------------------------------------------

UPGRADE_CHECK_ENV = "CODEVIRA_DAEMON_UPGRADE_CHECK_S"
DEFAULT_UPGRADE_CHECK_S = 60.0
#: Test hook: read the version from this file instead of the real package.
VERSION_FILE_ENV = "CODEVIRA_DAEMON_VERSION_FILE"
_VERSION_RE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.M)


def installed_version_on_disk() -> str | None:
    """The version the package files on disk declare now, or None if unreadable."""
    override = os.environ.get(VERSION_FILE_ENV)
    if override:
        path = Path(override)
    else:
        import mcp_server

        path = Path(mcp_server.__file__).with_name("__init__.py")
    try:
        m = _VERSION_RE.search(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    return m.group(1) if m else None


def _upgrade_check_interval() -> float:
    try:
        return max(
            float(os.environ.get(UPGRADE_CHECK_ENV, DEFAULT_UPGRADE_CHECK_S)), 0.05
        )
    except ValueError:
        return DEFAULT_UPGRADE_CHECK_S


def _reconcile_clients() -> None:
    """Once per install: update AI-tool entries to what this version writes."""
    from mcp_server.setup_daemon import reconcile_after_upgrade

    summary = reconcile_after_upgrade()
    if summary and summary["files_changed"]:
        print(
            f"Updated codevira entries in {summary['files_changed']} AI-tool "
            f"config file(s) for {summary['projects']} project(s); backups kept.",
            flush=True,
        )


def watch_for_upgrade(
    on_upgrade: Callable[[str, str], None],
    stop: threading.Event,
    *,
    read: Callable[[], str | None] | None = None,
    interval: float | None = None,
) -> None:
    """Call ``on_upgrade(old, new)`` once when the on-disk version changes.

    The baseline is what the disk says at start, not ``__version__``: after the
    re-exec the new process starts from the new file, so it cannot loop.
    """
    if read is None:
        # Version + file identity: a reinstall of the same version is an
        # upgrade too (the tool-call gate in server.py refuses on it).
        from mcp_server._code_identity import signature as read
    baseline = read()
    wait = _upgrade_check_interval() if interval is None else interval
    while not stop.wait(wait):
        now = read()
        if baseline is None:
            baseline = now
            continue
        if now is not None and now != baseline:
            on_upgrade(baseline, now)
            return


# ---------------------------------------------------------------------------
# Log size: stdout/stderr go to ~/.codevira/logs/daemon.log, opened in append
# mode by `daemon start` and by launchd, so the daemon cannot reopen it.
# Copy-then-truncate keeps it bounded without the writers noticing: an
# append-mode descriptor simply continues at the new end of the file.
# ---------------------------------------------------------------------------

LOG_MAX_ENV = "CODEVIRA_DAEMON_LOG_MAX_BYTES"
DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_KEEP = 2


#: Rotation failures already reported, so a persistent one is logged once
#: instead of on every check (the check runs every upgrade interval).
_rotation_warned: set[tuple[str, int | None]] = set()


def rotate_log(path: Path, max_bytes: int, keep: int = LOG_KEEP) -> bool:
    """If ``path`` is over ``max_bytes``: shift ``.1``..``.keep``, copy it to
    ``.1``, truncate it in place. Returns True when it rotated. Never raises.

    No log file means nothing to rotate (a daemon run in a terminal writes to
    the terminal), so that is silent. Any other failure is warned about once.
    """
    import shutil

    try:
        if path.stat().st_size <= max_bytes:
            return False
        for i in range(keep - 1, 0, -1):
            src = path.with_name(f"{path.name}.{i}")
            if src.exists():
                os.replace(src, path.with_name(f"{path.name}.{i + 1}"))
        shutil.copyfile(path, path.with_name(f"{path.name}.1"))
        os.truncate(path, 0)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        key = (str(path), exc.errno)
        if key not in _rotation_warned:
            _rotation_warned.add(key)
            logger.warning("daemon log rotation skipped: %s", exc)
        return False


def _log_max_bytes() -> int:
    try:
        return max(int(os.environ.get(LOG_MAX_ENV, DEFAULT_LOG_MAX_BYTES)), 1024)
    except ValueError:
        return DEFAULT_LOG_MAX_BYTES


def keep_log_bounded(stop: threading.Event, *, interval: float | None = None) -> None:
    """Rotate the daemon log whenever it grows past the limit, until ``stop``."""
    from mcp_server.daemon_service import log_path

    wait = _upgrade_check_interval() if interval is None else interval
    while not stop.wait(wait):
        rotate_log(log_path(), _log_max_bytes())


def bind_loopback(port: int) -> Any:
    """Bind 127.0.0.1:port (0 = any free port). Never anything but loopback.

    Binding through uvicorn's own helper (rather than ``import socket``) keeps
    this module off the network-client import list that
    ``tests/test_egress_boundary.py`` enforces: the daemon LISTENS, it never
    dials out. The helper reports a busy port by exiting; that is turned back
    into the ``OSError`` callers expect.

    Windows needs a socket option uvicorn's helper does not set, so there the
    socket comes from ``egress``.
    """
    if sys.platform == "win32":
        from mcp_server.egress import bind_loopback_socket

        return bind_loopback_socket(port)
    import uvicorn

    config = uvicorn.Config("mcp_server.daemon:create_app", host=BIND_HOST, port=port)
    try:
        return config.bind_socket()
    except SystemExit as exc:
        raise OSError(f"{BIND_HOST}:{port} is already in use") from exc


def _restart_in_place(argv: list[str]) -> None:
    """Run ``argv`` (``[python, ...]``) in this daemon's place.

    POSIX replaces the process, so the pid stays and launchd keeps tracking
    it. Windows has no such call (``os.execv`` starts a new process and does
    not quote arguments), so a detached replacement is started instead and
    the caller exits.
    """
    if sys.platform != "win32":
        os.execv(argv[0], argv)
        return
    env = dict(os.environ)
    python = _procs.python_executable(env)
    subprocess.Popen(
        [python, *argv[1:]],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout,  # keeps appending to the daemon log
        stderr=sys.stderr,
        close_fds=True,
        **_procs.detached_popen_kwargs(),
    )


def run_daemon(port: int = DEFAULT_PORT) -> int:
    """Run the daemon in the foreground until SIGINT/SIGTERM. Returns an exit code."""
    import atexit
    from datetime import datetime, timezone

    import uvicorn

    try:
        sock = bind_loopback(port)
    except OSError as exc:
        print(
            f"Error: cannot listen on {BIND_HOST}:{port}: {exc}\n"
            "  Another codevira daemon (or program) already uses this port. "
            "Stop it, or pick another with --port.",
            file=sys.stderr,
        )
        return 1
    real_port = sock.getsockname()[1]

    try:
        from mcp_server.crash_logger import install_global_handler

        install_global_handler()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not install crash handler: %s", exc)

    token = get_or_create_token()
    server: Any = None

    def _on_shutdown() -> None:
        server.should_exit = True

    app = create_app(
        port=real_port,
        token=token,
        token_source=TokenFileWatcher(token),
        on_shutdown=_on_shutdown,
    )

    started_at = datetime.now(timezone.utc).isoformat()
    write_info(real_port, started_at)
    atexit.register(remove_info)
    try:
        from mcp_server._mcp_registry import register, unregister

        register(transport="daemon", project_root=None)
        atexit.register(unregister)
    except Exception as exc:  # noqa: BLE001
        logger.warning("MCP registry write skipped: %s", exc)

    print(
        f"codevira daemon listening on http://{BIND_HOST}:{real_port}/mcp "
        f"(pid {os.getpid()})",
        flush=True,
    )
    config = uvicorn.Config(
        app,
        log_level="warning",
        proxy_headers=False,  # we trust only the real peer; no X-Forwarded-*
        server_header=False,
    )
    server = uvicorn.Server(config)
    upgraded: list[str] = []
    stop_watch = threading.Event()

    def _on_upgrade(old: str, new: str) -> None:
        from mcp_server._code_identity import version_of

        old, new = version_of(old), version_of(new)
        logger.warning("codevira %s -> %s installed; restarting the daemon", old, new)
        print(f"codevira {old} -> {new} installed; restarting", flush=True)
        upgraded.append(new)
        server.should_exit = True

    threading.Thread(
        target=watch_for_upgrade,
        args=(_on_upgrade, stop_watch),
        daemon=True,
        name="codevira-daemon-upgrade-watch",
    ).start()
    threading.Thread(
        target=_reconcile_clients,
        daemon=True,
        name="codevira-daemon-reconcile",
    ).start()
    threading.Thread(
        target=keep_log_bounded,
        args=(stop_watch,),
        daemon=True,
        name="codevira-daemon-log-rotate",
    ).start()
    try:
        server.run(sockets=[sock])
    finally:
        stop_watch.set()
        remove_info()
        with contextlib.suppress(OSError):
            sock.close()
    if upgraded:
        with contextlib.suppress(Exception):
            from mcp_server._mcp_registry import unregister

            unregister()
        from mcp_server.daemon_supervisor import EXIT_RESTART, SUPERVISED_ENV

        if os.environ.get(SUPERVISED_ENV) == "1":
            # The Windows supervisor starts the new code; a replacement we
            # started ourselves would run beside the one it starts.
            return EXIT_RESTART
        argv = [
            sys.executable,
            "-m",
            "mcp_server",
            "daemon",
            "run",
            "--port",
            str(real_port),
        ]
        try:
            _restart_in_place(argv)
            return 0  # reached only on Windows, where a replacement now runs
        except OSError as exc:
            # Exit non-zero so launchd (KeepAlive: SuccessfulExit=false) restarts it.
            print(f"Error: could not restart after upgrade: {exc}", file=sys.stderr)
            return 75
    return 0
