"""
paths.py — Centralized path resolution for Codevira.

Resolution priority for get_data_dir():
  1. Centralized ~/.codevira/projects/<key>/ — new in v1.6 (keyed by project path)
  2. Git remote lookup — survives directory renames
  3. Legacy <project_root>/.codevira/ — backward compat for existing projects
  4. Default to centralized path for brand-new projects

Project root discovery (get_project_root()):
  - Uses --project-dir CLI override if set
  - Walks upward from cwd looking for project markers:
    .git, pyproject.toml, package.json, go.mod, Cargo.toml, .codevira/
  - Falls back to cwd if no marker found

Performance notes:
  - get_data_dir() result is cached per project root (_data_dir_cache).
    First call may spawn one `git remote` subprocess and scan metadata files;
    every subsequent call for the same root is a dict lookup (~0µs).
  - Call invalidate_data_dir_cache() after init/migration to force re-resolution.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import re
import subprocess
import contextlib
import functools
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)

# Allow overriding project directory via CLI flag (e.g. for Google Antigravity
# which doesn't support the `cwd` option in its MCP config) or via the
# CODEVIRA_PROJECT_DIR env var (v3.0.0 round-3 — for IDE MCP configs like
# Claude Desktop's mcpServers entry that pass no CLI args and have no
# meaningful working directory to anchor on).
_project_dir_override: Path | None = None
_PROJECT_DIR_ENV = "CODEVIRA_PROJECT_DIR"

# D000118 — project-root pin. get_project_root() used to re-resolve from
# Path.cwd() on every call, so a cwd change between record() and search() bound
# them to two different .codevira stores (non-monotonic / duplicate ids, reads
# that missed just-written records). We pin the first resolved root and reuse
# it; a later cwd/env drift logs a WARN but the pinned root wins.
#
# v3.7.0 (Phase 31) — the pin is a ContextVar, NOT a plain module global, so it
# is scoped per asyncio task/request. This is what makes a SINGLE MCP process
# safely serve MULTIPLE projects concurrently (the multiplex): each request
# runs in its own context (asyncio copies context per Task), so one request's
# pin can't clobber another's. Within one request the D000118 guarantee is
# unchanged. NOT a revert of D000118 — the pin logic is identical; only its
# scope narrows from process to request.
_pinned_root: ContextVar[Path | None] = ContextVar("codevira_pinned_root", default=None)
_drift_warned: set[Path] = set()

# v3.7.1 — the pin is OWNED BY THE TASK THAT SET IT.
#
# Problem being solved: a ContextVar set in an ancestor context (e.g. the
# `get_project_root()` call `main()` makes BEFORE `asyncio.run`) is inherited by
# every task the server spawns, and `_pinned_root.set(None)` can only clear it
# for the CURRENT task. The MCP SDK starts a fresh task per message
# (`tg.start_soon(self._handle_message, ...)`), so an explicit rebind took
# effect for exactly ONE tool call and every later call silently reverted to the
# inherited pin — the "my LH session returns UDAP's decisions" symptom.
#
# The first attempt used a plain module-global generation counter. That was a
# REGRESSION: bumping it invalidated the pin for every IN-FLIGHT task, so when
# one request rebound, a concurrent request's next call re-resolved against the
# other request's `_project_dir_override` (also a module global) and silently
# drifted into the wrong project — worse than the bug it replaced, since the
# drift warning below became unreachable.
#
# Recording the OWNER instead fixes both: a pin is only honored by the task that
# created it. An inherited pin has a foreign owner, so a fresh request re-
# resolves (fixing the original bug), while a task that pinned its own root
# keeps it no matter what siblings do (preserving the Phase 31 multiplex and the
# D000118 intra-request guarantee).
_pinned_owner: ContextVar[int | None] = ContextVar(
    "codevira_pinned_owner", default=None
)


def _current_owner() -> int | None:
    """Identify the current asyncio task, or None when running synchronously.

    Sync callers (CLI, tests) share the ``None`` owner, which preserves the
    original process-wide pin semantics for them.
    """
    # No task can be running if nothing has imported asyncio, and importing it
    # just to ask costs every hook process ~50 ms on Windows.
    asyncio = sys.modules.get("asyncio")
    if asyncio is None:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    return id(task) if task is not None else None


def reset_pinned_root() -> None:
    """Clear the project-root pin (+ drift warnings) for the current context.

    Called by set_project_dir / invalidate_data_dir_cache and by tests to keep
    the per-request pin from leaking. Idempotent.

    Deliberately does NOT reach into other tasks: a concurrent request's binding
    is its own business. Cross-task staleness is handled by pin ownership, not
    by invalidating everyone.
    """
    _pinned_root.set(None)
    _pinned_owner.set(None)
    _drift_warned.clear()


def set_project_dir(path: str | Path) -> None:
    """Override the project directory (called by CLI when --project-dir is passed).

    Also clears the data-dir cache AND the project-root pin so subsequent
    get_project_root()/get_data_dir() calls resolve against the new override,
    not a stale cached entry or an earlier-pinned root.
    """
    global _project_dir_override
    _project_dir_override = Path(path).resolve()
    invalidate_data_dir_cache()


# ---------------------------------------------------------------------------
# Daemon mode — ONE process, many projects, project identified PER REQUEST.
#
# stdio resolves the project once (override > env > cwd) and pins it. A shared
# daemon cannot: two agents on two projects hit the same process at the same
# time, so the only safe source of truth is the request itself. The daemon
# puts the project in a ContextVar before the MCP SDK sees the request; every
# task/thread the request spawns must carry it (see ``with_current_project``).
#
# In daemon mode ``_resolve_project_root`` NEVER falls back to cwd/env/override
# — an unbound call raises ``ProjectNotBoundError`` instead of silently writing
# to whatever directory the daemon was started in. That fallback is the exact
# cross-project leak this design exists to prevent. stdio is untouched: the
# flag is False and the ContextVar is never set.
# ---------------------------------------------------------------------------

_daemon_mode: bool = False

#: The absolute project folder the current request is bound to (daemon only).
_request_project: ContextVar[Path | None] = ContextVar(
    "codevira_request_project", default=None
)

#: Why the request is unbound, when the client sent something unusable
#: (relative path, empty header). Surfaces in the project_not_bound hint.
_request_bind_problem: ContextVar[str | None] = ContextVar(
    "codevira_request_bind_problem", default=None
)


#: Optional per-request session id (daemon only), from ``X-Codevira-Session``.
#: One daemon serves many agents, so the process-wide fallback id would blur
#: their session logs together; a client that names its session keeps its own.
_request_session: ContextVar[str | None] = ContextVar(
    "codevira_request_session", default=None
)

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def clean_session_id(raw: str | None) -> str | None:
    """A client-supplied session id if it is safe to store, else ``None``.

    Session ids end up in file names, JSONL rows and log lines, so anything
    outside a conservative charset (or longer than 128 chars) is ignored and
    the normal fallback applies, rather than trusted.
    """
    if raw is None:
        return None
    text = raw.strip()
    return text if _SESSION_ID_RE.fullmatch(text) else None


#: Optional per-request tool name (daemon only), from ``X-Codevira-IDE``.
#: stdio entries name their tool with the ``CODEVIRA_IDE`` env var, but every
#: HTTP entry shares the daemon's one process env, so without this every record
#: written through the daemon said ``ide: "unknown"`` (4.3.1).
_request_ide: ContextVar[str | None] = ContextVar("codevira_request_ide", default=None)

_IDE_RE = re.compile(r"[a-z0-9_-]{1,32}")


def clean_ide(raw: str | None) -> str | None:
    """A client-supplied tool name if it is safe to store, else ``None``.

    Lower-cased; anything outside ``[a-z0-9_-]{1,32}`` is ignored (the env var
    or ``"unknown"`` then applies) rather than written into provenance.
    """
    if raw is None:
        return None
    text = raw.strip().lower()
    return text if _IDE_RE.fullmatch(text) else None


def current_request_ide() -> str | None:
    """The tool the current request named, or ``None`` (always None in stdio)."""
    return _request_ide.get()


@contextlib.contextmanager
def bound_ide(ide: str | None) -> Iterator[None]:
    """Carry ``ide`` as the request's tool name for the block (``None`` = unset)."""
    tok = _request_ide.set(clean_ide(ide))
    try:
        yield
    finally:
        _request_ide.reset(tok)


def current_request_session() -> str | None:
    """The session id the current request declared, or ``None`` (always None in stdio)."""
    return _request_session.get()


@contextlib.contextmanager
def bound_session(session_id: str | None) -> Iterator[None]:
    """Carry ``session_id`` as the request's session for the block (``None`` = unset)."""
    tok = _request_session.set(clean_session_id(session_id))
    try:
        yield
    finally:
        _request_session.reset(tok)


class ProjectNotBoundError(ValueError):
    """A daemon request arrived without a usable project.

    Subclasses ``ValueError`` on purpose, like :class:`ProjectFolderMissingError`:
    background work that already catches ``ValueError`` degrades quietly, while
    the tool dispatcher turns it into a loud ``project_not_bound`` refusal.
    """

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail or project_not_bound_hint())


def project_not_bound_hint(problem: str | None = None) -> str:
    """WHAT / WHY / FIX for a request that named no (usable) project."""
    extra = f" ({problem})" if problem else ""
    return (
        "This request did not say which project it belongs to"
        f"{extra}, so codevira did not read or write anything. Fix: send the "
        "header `X-Codevira-Project: <absolute path of the project folder>` "
        "with every request (or add `?project=<absolute path>` to the MCP "
        "URL)."
    )


def enable_daemon_mode() -> None:
    """Switch this process to per-request project resolution (daemon only)."""
    global _daemon_mode
    _daemon_mode = True


def is_daemon_mode() -> bool:
    return _daemon_mode


def current_request_project() -> Path | None:
    """The project the current request is bound to, or ``None`` (always None in stdio)."""
    return _request_project.get()


def current_bind_problem() -> str | None:
    return _request_bind_problem.get()


@contextlib.contextmanager
def bound_project(
    root: Path | str | None, problem: str | None = None
) -> Iterator[None]:
    """Bind ``root`` as the request project for the duration of the block.

    ``None`` leaves the request explicitly unbound (daemon: every tool then
    refuses). Always restores the previous binding.
    """
    tok = _request_project.set(Path(root) if root is not None else None)
    tok2 = _request_bind_problem.set(problem)
    try:
        yield
    finally:
        _request_bind_problem.reset(tok2)
        _request_project.reset(tok)


def with_current_project(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap ``fn`` so it runs bound to the CURRENT request's project.

    Use for every thread/Timer started while handling a request: a new
    ``threading.Thread`` starts with an EMPTY context, so without this it would
    resolve no project (daemon: refuse) or, worse, the wrong one. Captures the
    binding when called, not when the thread runs. A no-op in stdio (the
    ContextVar is never set), so stdio threads behave exactly as before.
    """
    root = _request_project.get()
    session = _request_session.get()
    ide = _request_ide.get()
    if root is None and session is None and ide is None:
        return fn

    @functools.wraps(fn)
    def _run(*args: Any, **kwargs: Any) -> Any:
        with contextlib.ExitStack() as stack:
            if root is not None:
                stack.enter_context(bound_project(root))
            if session is not None:
                stack.enter_context(bound_session(session))
            if ide is not None:
                stack.enter_context(bound_ide(ide))
            return fn(*args, **kwargs)

    return _run


def resolve_request_project(raw: str | None) -> tuple[Path | None, str | None]:
    """Turn a client-supplied project string into ``(root, problem)``.

    Absolute path required. An existing folder goes through the normal project
    discovery (walk up to the nearest marker). A path that does NOT exist is
    bound as-is, never walked upward: walking would silently adopt a parent
    directory that happens to hold a ``.git`` and write that project's memory
    for a folder the user has deleted. Bound as-is, the vanished-folder gate
    answers with its own ``project_folder_missing`` message.
    """
    if raw is None or not raw.strip():
        return None, None
    text = raw.strip()
    if "\x00" in text:
        return None, "the project path contains a NUL byte"
    path = Path(text)
    if not path.is_absolute():
        return None, f"`{text}` is not an absolute path"
    try:
        resolved = path.resolve()
        if resolved.is_dir():
            return _discover_project_root(resolved), None
        return resolved, None
    except (OSError, RuntimeError) as exc:
        return None, f"could not resolve `{text}`: {exc}"


# ---------------------------------------------------------------------------
# Path-key helpers (for centralized storage)
# ---------------------------------------------------------------------------

#: Markers that identify a project root when walking upward.
# Checked in this order, one stat each, on every tool call. Any one marker
# makes the folder a root, so the order only decides how soon the check stops:
# ``.codevira`` first (every initialized project has it), then ``.git``. A set
# here iterated in a per-process random order (string hashing), so the same
# project cost 1 stat in one process and 6 in the next.
_PROJECT_MARKERS = (
    ".codevira",
    ".git",
    "pyproject.toml",
    "package.json",
    "go.mod",
    "Cargo.toml",
)


#: Maximum length of the human-readable portion of a project key.
#: Filesystem `ENAMETOOLONG` limit is typically 255 bytes total for any
#: single path component on macOS APFS / Linux ext4. The slug is used as
#: a directory name under ``~/.codevira/projects/<slug>/`` and we also
#: append ``/graph/graph.db`` etc., so the slug itself must be well below
#: 255. Cap at 180 chars; the 8-char hash suffix preserves uniqueness
#: for collisions between paths that differ only after the truncation
#: point. Caught by Week-2 edge-case test (50-level-deep paths).
_MAX_KEY_LEN = 180


def _sanitize_path_key(abs_path: str | Path) -> str:
    """Convert an absolute path to a filesystem-safe key string.

    Uses a short hash suffix to prevent collisions between paths that
    differ only in separator characters (e.g. /foo-bar vs /foo/bar),
    drive letters (D:\\Projects\\Foo vs C:\\Projects\\Foo), or — since
    Week 2 — paths that differ only after the truncation point.

    Examples:
        /Users/alice/Projects/Foo            → Users_alice_Projects_Foo_a1b2c3d4
        /very/deeply/nested/.../50-levels    → very_deeply_nested..._a1b2c3d4
                                                (truncated at 180 chars; hash
                                                preserves uniqueness)

    Filesystem safety: the full slug (key + hash) is capped to ~189 chars,
    well under 255-byte ENAMETOOLONG limit on common filesystems.
    """
    import hashlib

    resolved = str(Path(abs_path).resolve())
    # Hash the FULL resolved path (before any lossy transforms) for uniqueness
    path_hash = hashlib.sha256(resolved.encode()).hexdigest()[:8]
    # Strip drive letter and leading separators for the human-readable part
    stripped = re.sub(r"^[A-Za-z]:", "", resolved)  # Windows drive letter
    stripped = stripped.lstrip("/\\")
    # Replace path separators with underscores (not hyphens — preserves
    # literal hyphens in directory names as distinct from separators)
    key = re.sub(r"[/\\]", "_", stripped)
    # Replace any remaining non-safe chars with hyphens
    key = re.sub(r"[^a-zA-Z0-9._-]", "-", key)
    # Collapse consecutive underscores/hyphens
    key = re.sub(r"[_-]{2,}", "_", key)
    key = key.strip("_-")
    # Cap human-readable portion to keep total slug under 255 bytes
    # (key + "_" + 8-char hash → max ~189). Caught by Week-2 deep-path
    # edge-case test — without this, deeply nested project paths
    # produced ENAMETOOLONG when codevira tried to mkdir the project dir.
    if len(key) > _MAX_KEY_LEN:
        key = key[:_MAX_KEY_LEN].rstrip("_-")
    return f"{key}_{path_hash}"


def _get_git_remote_url(project_root: Path) -> str | None:
    """Return the git remote 'origin' URL for project_root, or None."""
    try:
        result = subprocess.run(
            ["git", "-C", str(project_root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
        if result.returncode == 0:
            url = result.stdout.strip()
            return url if url else None
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return None


#: In-repo ``.codevira/`` files that hold MEMORY (not the opt-in marker).
#: These must never be git-tracked: if committed, they travel to any clone
#: or copy of the repo, silently sharing one project's decisions/sessions
#: with an unrelated project (the v3.7.1 cross-project-bleed root cause).
_MEMORY_FILES = ("decisions.jsonl", "sessions.jsonl", "outcomes.jsonl")


def git_tracked_memory_files(project_root: Path) -> list[str]:
    """Return the ``.codevira/`` memory files git currently tracks, if any.

    ``.gitignore`` does NOT untrack a file that was committed before the
    ignore rule existed (older codevira versions committed
    ``.codevira/decisions.jsonl``). Such a file keeps traveling via git —
    so a project copied/cloned from another inherits its memory. This detects
    that condition. Best-effort: returns ``[]`` when not a git repo / git is
    unavailable. Paths are returned as git reports them (repo-relative).
    """
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(project_root),
                "ls-files",
                *[f".codevira/{f}" for f in _MEMORY_FILES],
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line.strip()]


def untrack_git_memory_files(project_root: Path) -> list[str]:
    """Stop git from tracking ``.codevira/`` memory files (keep them on disk).

    Runs ``git rm --cached`` on each tracked memory file so it is removed from
    the index (and future clones) while the local copy — the actual memory —
    is preserved. Returns the list of files untracked (``[]`` if none were
    tracked). Best-effort; never raises.
    """
    tracked = git_tracked_memory_files(project_root)
    if not tracked:
        return []
    try:
        subprocess.run(
            ["git", "-C", str(project_root), "rm", "--cached", "--quiet", *tracked],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    return tracked


def _find_project_by_git_remote(remote_url: str | None) -> Path | None:
    """Scan ~/.codevira/projects/ for a project whose metadata.json matches remote_url.

    v3.7.1 fix E (cross-project memory bleed): match ONLY on a non-empty
    remote. A None/empty ``remote_url`` must never match — otherwise it
    equals the ``git_remote: null`` stored for EVERY project without a git
    remote, so the first-scanned no-remote project's data dir is returned for
    all of them, silently sharing decisions across unrelated projects. We also
    skip stored empty/None ``git_remote`` values for the same reason (only a
    real remote-to-remote match is meaningful for rename-survival).
    """
    if not remote_url:
        return None
    projects_dir = get_global_home() / "projects"
    if not projects_dir.exists():
        return None

    # v3.7.1: collect ALL matches, then choose deterministically.
    #
    # Two problems with returning the first glob hit:
    #   1. A match on metadata.json ALONE let a GHOST dir (metadata written by a
    #      scan, no config.yaml, no real store) out-rank a genuinely initialized
    #      project — "a populated store loses to an empty one".
    #   2. glob() order is filesystem-dependent, so with several matching dirs
    #      (clones and forks share an `origin`) the winner varied between runs
    #      and between machines.
    # We now require a real store (config.yaml present) and sort by path so the
    # result is stable.
    # Imported here: storage.atomic imports this module.
    from mcp_server.storage.atomic import read_text_tolerant

    matches: list[Path] = []
    for meta_file in sorted(projects_dir.glob("*/metadata.json")):
        try:
            meta = json.loads(read_text_tolerant(meta_file))
        except (json.JSONDecodeError, OSError):
            continue
        stored = meta.get("git_remote")
        if not (stored and stored == remote_url):
            continue
        candidate = meta_file.parent
        if not (candidate / "config.yaml").is_file():
            logger.debug(
                "git-remote match at %s ignored: no config.yaml (ghost dir).",
                candidate,
            )
            continue
        matches.append(candidate)

    if not matches:
        return None
    if len(matches) > 1:
        logger.warning(
            "git remote %s matches %d centralized stores (%s); using %s. "
            "Clones/forks of one repo share a remote — pass --project-dir or "
            "set CODEVIRA_PROJECT_DIR to bind explicitly.",
            remote_url,
            len(matches),
            ", ".join(m.name for m in matches),
            matches[0].name,
        )
    return matches[0]


# ---------------------------------------------------------------------------
# Project root discovery
# ---------------------------------------------------------------------------


# Resolved form of each absolute start folder. resolve() is GetFinalPathName on
# Windows, which costs ~1 ms on some machines, and this runs on every tool
# call with the same few folders. Relative paths are not cached (they depend
# on the cwd). Cleared by invalidate_data_dir_cache (set_project_dir, init,
# migration); bounded so a process that wanders many folders stays small.
_resolved_start_cache: dict[str, Path] = {}
_RESOLVED_START_MAX = 64


def _resolve_start(start: Path) -> Path:
    if not start.is_absolute():
        return start.resolve()
    key = str(start)
    hit = _resolved_start_cache.get(key)
    if hit is None:
        hit = start.resolve()
        if len(_resolved_start_cache) >= _RESOLVED_START_MAX:
            _resolved_start_cache.clear()
        _resolved_start_cache[key] = hit
    return hit


def _discover_project_root(start: Path) -> Path:
    """Walk upward from *start* to find the nearest project root.

    A project root is any ancestor directory that contains at least one
    of: .git, pyproject.toml, package.json, go.mod, Cargo.toml, .codevira/

    Stops at the first match so that nested repos return the inner root.
    Falls back to *start* if no marker is found.

    ``$HOME`` and system top-levels are NEVER returned even when they carry
    a marker: codevira's own global home lives at ``~/.codevira``, so ``$HOME``
    ALWAYS has a ``.codevira`` "marker". Without this skip, every marker-less
    folder under ``$HOME`` (e.g. a fresh project you're about to ``init``)
    resolved to ``$HOME`` and got refused. The skip lets the walk fall through
    to the real ``start`` directory instead.
    """
    start = _resolve_start(start)
    for candidate in (start, *start.parents):
        # Already resolved, so skip the second resolve() (a costly
        # GetFinalPathName call on Windows; this runs on every tool call).
        if _invalid_root_reason(candidate, candidate) is not None:
            continue  # never resolve to $HOME / a system top-level
        for marker in _PROJECT_MARKERS:
            if (candidate / marker).exists():
                return candidate
    return start


def _resolve_project_root() -> Path:
    """Resolve the project root from override / env / cwd (no pinning).

    Resolution order:
      1. ``--project-dir`` CLI flag (via ``set_project_dir()``) — wins
         over everything else.
      2. ``$CODEVIRA_PROJECT_DIR`` env var — for IDE MCP configs
         (Claude Desktop, Codex, etc.) that spawn ``codevira serve``
         with no CLI args and no meaningful cwd to anchor on. Added in
         v3.0.0 round-3 after the AgentStore Claude-Desktop pin caught
         that ``env`` blocks in MCP config were being silently ignored.
      3. ``Path.cwd()`` — discover from current working directory by
         walking upward looking for project markers (.git,
         pyproject.toml, package.json, etc.). Falls back to cwd
         if no marker found.
    """
    if _daemon_mode:
        bound = _request_project.get()
        if bound is None:
            raise ProjectNotBoundError(
                project_not_bound_hint(_request_bind_problem.get())
            )
        return bound  # already discovered when the request was bound
    if _project_dir_override is not None:
        return _discover_project_root(_project_dir_override)
    env_override = os.environ.get(_PROJECT_DIR_ENV)
    if env_override:
        return _discover_project_root(Path(env_override))
    return _discover_project_root(Path.cwd())


def get_project_root() -> Path:
    """Return the project root directory, pinned for the process life.

    Resolves via :func:`_resolve_project_root` (override > env > cwd) on the
    FIRST call and pins the result. Every later call returns that pinned root
    so record()/search() stay bound to a single ``.codevira`` store even if
    the process's cwd changes in between (D000118). A drift — a later
    resolution that differs from the pin — logs a WARN once per drifted target
    but the pinned root still wins. The pin is cleared by
    :func:`set_project_dir` / :func:`invalidate_data_dir_cache`.
    """
    resolved = _resolve_project_root()
    if _daemon_mode:
        # The request binding IS the pin, and it is exact. The D000118 pin
        # exists to stop a drifting cwd from re-pointing a stdio server; here
        # nothing drifts, and a stale pin would be actively wrong: code that
        # re-binds inside one call (the memory fan-out flushing another
        # project's records) would be answered with the first project.
        return resolved
    pinned = _pinned_root.get()
    # Only honor a pin this task set itself. A pin with a foreign owner was
    # INHERITED from an ancestor context (asyncio copies the context into each
    # task), so it says nothing about what THIS request should bind to — treat
    # it as absent and resolve fresh. This is what makes an explicit rebind
    # apply to every later request instead of just the one that performed it,
    # without letting one request's rebind disturb a concurrent one.
    if pinned is None or _pinned_owner.get() != _current_owner():
        _pinned_root.set(resolved)
        _pinned_owner.set(_current_owner())
        return resolved
    if resolved != pinned and resolved not in _drift_warned:
        _drift_warned.add(resolved)
        logger.warning(
            "get_project_root: project-root drift — resolved %s but keeping "
            "pinned root %s for this request (D000118). record()/search() stay "
            "bound to one store; call set_project_dir() to re-pin deliberately.",
            resolved,
            pinned,
        )
    return pinned


# ---------------------------------------------------------------------------
# Project-root validation (v1.8.1 — refuse $HOME and system dirs)
# ---------------------------------------------------------------------------

#: Absolute paths that must never be a project root. These are top-level user
#: or system directories where treating them as a project causes the watcher
#: to walk huge unrelated trees (``~/Library/Group Containers/...``,
#: ``/var/log``, etc.) and crash on EINTR / permission errors. macOS
#: aggressively symlinks system top-levels (``/etc -> /private/etc``,
#: ``/var -> /private/var``, ``/tmp -> /private/tmp``,
#: ``/home -> /System/Volumes/Data/home``) so the resolved forms are
#: listed too — ``Path("/etc").resolve()`` returns ``/private/etc`` on
#: macOS, and our equality check has to catch that.
_FORBIDDEN_PROJECT_ROOTS: frozenset[Path] = frozenset(
    {
        Path("/"),
        Path("/Users"),
        Path("/home"),
        Path("/System/Volumes/Data/home"),  # macOS resolved /home
        Path("/tmp"),
        Path("/private/tmp"),  # macOS resolved /tmp
        Path("/var"),
        Path("/private/var"),  # macOS resolved /var
        Path("/etc"),
        Path("/private/etc"),  # macOS resolved /etc
        Path("/opt"),
    }
)


def is_invalid_project_root(p: Path) -> str | None:
    """Return a human-readable rejection reason if ``p`` shouldn't be a
    project root, else ``None``.

    Refuses ``$HOME`` and known system top-levels (``/``, ``/Users``,
    ``/home``, ``/tmp``, ``/var``, ``/etc``, ``/opt``, plus the
    macOS-resolved ``/private/...`` and ``/System/Volumes/Data/home``
    forms). Treating any of these as a project causes the background
    watcher to walk huge unrelated trees — see v1.8.1 crash-log
    analysis: 41 ``InterruptedError`` crashes traced to a rogue
    ``$HOME``-rooted project bootstrapped on v1.8.0.

    Symlink-aware via ``Path.resolve()``: a symlinked ``$HOME`` or a path
    that resolves into ``/private/tmp`` is correctly rejected. We also
    check the *unresolved* input — on platforms where a forbidden top
    isn't a symlink, that's the only form we'd see. If ``.resolve()``
    itself raises (filesystem race, dangling symlink) we still check the
    raw input and return ``None`` only if neither matches; we never want
    to mask weirdness as "valid".
    """
    try:
        resolved: Path | None = p.resolve()
    except (OSError, RuntimeError):
        resolved = None
    return _invalid_root_reason(p, resolved)


#: (str(Path.home()), its resolved form). Path.home() reads the environment,
#: so the key notices a changed HOME/USERPROFILE; only the resolve() is saved.
_home_cache: tuple[str, Path | None] | None = None


def _resolved_home() -> Path | None:
    global _home_cache
    try:
        raw = str(Path.home())
    except (OSError, RuntimeError):
        return None
    cached = _home_cache
    if cached is not None and cached[0] == raw:
        return cached[1]
    try:
        home: Path | None = Path(raw).resolve()
    except (OSError, RuntimeError):
        home = None
    _home_cache = (raw, home)
    return home


def _invalid_root_reason(p: Path, resolved: Path | None) -> str | None:
    """:func:`is_invalid_project_root` with ``p.resolve()`` already done."""
    candidates: list[Path] = [p]
    if resolved is not None and resolved != p:
        candidates.append(resolved)
    home = _resolved_home()
    if home is not None:
        for cand in candidates:
            if cand == home:
                return (
                    f"$HOME ({cand}) is not a project. "
                    f"cd into a real project subdirectory first."
                )
    for cand in candidates:
        if cand in _FORBIDDEN_PROJECT_ROOTS:
            return f"{cand} is a system directory, not a project."
    if sys.platform == "win32":
        for cand in candidates:
            if _is_windows_system_dir(cand, home):
                return f"{cand} is a system directory, not a project."
    return None


_SYSTEM_DIR_VARS = ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData")
_system_dirs_cache: (
    tuple[tuple[str | None, ...], tuple[str | None, frozenset[str]]] | None
) = None


def _windows_system_dirs(home: Path | None) -> tuple[str | None, frozenset[str]]:
    """(normcased SystemRoot, normcased exact system folders), cached per env."""
    global _system_dirs_cache
    key = (
        os.environ.get("SystemRoot"),
        *(os.environ.get(name) for name in _SYSTEM_DIR_VARS),
        os.environ.get("SystemDrive", "C:"),
        str(home) if home is not None else None,
    )
    cached = _system_dirs_cache
    if cached is not None and cached[0] == key:
        return cached[1]
    system_root = key[0]
    exact = [os.environ.get(name) for name in _SYSTEM_DIR_VARS]
    exact.append(os.environ.get("SystemDrive", "C:") + "\\Users")
    if home is not None:
        exact.append(str(home.parent))
    value = (
        os.path.normcase(str(Path(system_root))) if system_root else None,
        frozenset(os.path.normcase(str(Path(v))) for v in exact if v),
    )
    _system_dirs_cache = (key, value)
    return value


def _is_windows_system_dir(cand: Path, home: Path | None) -> bool:
    """Drive and share roots, Windows, Program Files, ProgramData, C:\\Users.

    ``_FORBIDDEN_PROJECT_ROOTS`` lists POSIX paths, which never equal a path
    with a drive letter, so Windows had no protection at all: a marker or a
    write at ``C:\\`` made the whole drive one project. Windows paths compare
    case-insensitively; the ``\\\\?\\`` long-path prefix is dropped first.
    """
    text = str(cand)
    if text.startswith("\\\\?\\") and not text.startswith("\\\\?\\UNC\\"):
        cand = Path(text[4:])
    if cand.parent == cand:  # C:\ or \\server\share
        return True
    system_root, exact = _windows_system_dirs(home)
    norm = os.path.normcase(str(cand))
    if system_root and (
        norm == system_root or norm.startswith(system_root.rstrip("\\") + "\\")
    ):
        return True
    return norm in exact


class ProjectFolderMissingError(ValueError):
    """The project's folder no longer exists (moved, renamed or deleted).

    Subclasses ``ValueError`` on purpose (locked D000140): background work that
    already catches ``ValueError`` degrades quietly, while tool calls turn it
    into a loud ``project_folder_missing`` refusal. It is never swallowed into
    an empty-but-successful result.
    """

    def __init__(self, project_root: Path | str, detail: str | None = None) -> None:
        self.project_root = str(project_root)
        super().__init__(
            detail
            or (
                f"The project folder {self.project_root} no longer exists "
                f"(it was moved, renamed or deleted), so nothing was saved. "
                f"Fix: reopen the project from its new location (restart the "
                f"AI tool in that folder) so codevira follows it."
            )
        )


def broken_worktree_message(worktree: Path | str, main: Path | str) -> str:
    """WHAT / WHY / FIX for a linked worktree whose main checkout has moved."""
    return (
        f"{worktree} is a linked git worktree whose main checkout {main} is no "
        f"longer there (it was moved, renamed or deleted). Its memory lives in "
        f"the main checkout, so nothing was saved. Fix: run `git worktree "
        f"repair {worktree}` from the main checkout's new location."
    )


def project_root_exists(project_root: Path | str) -> bool:
    """True iff ``project_root`` is an existing directory.

    The one shared predicate behind every "refuse to recreate a vanished
    project" guard. Deliberately separate from :func:`is_invalid_project_root`,
    which allows non-existent paths on purpose (doctor C13 inspects them).
    """
    try:
        return Path(project_root).is_dir()
    except OSError:
        return False


def require_project_root(project_root: Path | str) -> None:
    """Raise :class:`ProjectFolderMissingError` unless the folder exists."""
    if not project_root_exists(project_root):
        raise ProjectFolderMissingError(project_root)


def mkdir_in_project(directory: Path, project_root: Path | None = None) -> None:
    """``directory.mkdir(parents=True, exist_ok=True)`` that never resurrects
    a vanished project root.

    ``mkdir(parents=True)`` silently rebuilds every missing ancestor, so a
    writer whose project folder was renamed away would recreate the old path
    and start a second, empty store. Costs nothing when ``directory`` already
    exists. ``project_root`` defaults to the current project root; a directory
    outside that root is created as before.

    Raises:
        ProjectFolderMissingError: ``directory`` lies inside a project root
            that no longer exists.
    """
    if directory.is_dir():
        return
    try:
        root = project_root if project_root is not None else get_project_root()
    except (OSError, ValueError):
        # No project to protect (e.g. the cwd itself was deleted): this is a
        # plain directory, so create it as any absolute path would be.
        directory.mkdir(parents=True, exist_ok=True)
        return
    if not project_root_exists(root):
        try:
            directory.resolve().relative_to(Path(root).resolve())
        except ValueError:
            pass  # not inside the project — nothing of ours to resurrect
        else:
            raise ProjectFolderMissingError(root)
    directory.mkdir(parents=True, exist_ok=True)


def is_ephemeral_project_path(p: Path) -> bool:
    """Return True if ``p`` lives under an OS temp directory.

    Used to keep transient pytest / scratch projects out of the
    cross-machine registry that ``codevira projects`` lists. Best-effort —
    never raises.

    Detection is by **temp-directory ancestry ONLY** — deliberately NOT
    by substring markers like ``pytest-``. A real project named
    ``pytest-django`` (or any path that merely *contains* such a token)
    must never be classified ephemeral, or codevira would silently hide a
    user's real project. The genuine pytest / scratch dirs always live
    under the system temp root
    (``/private/var/folders/.../pytest-of-<user>/...`` on macOS,
    ``/tmp/pytest-of-...`` on Linux), so ancestry is both sufficient and
    safe.

    Args:
        p: The candidate project root.

    Returns:
        True only when ``p`` resolves under a temp root; False otherwise.
    """
    import tempfile

    try:
        try:
            resolved = p.resolve()
        except (OSError, RuntimeError):
            resolved = p

        temp_roots: list[Path] = []
        try:
            temp_roots.append(Path(tempfile.gettempdir()).resolve())
        except (OSError, RuntimeError):
            pass
        temp_roots += [
            Path("/tmp"),
            Path("/private/tmp"),
            Path("/var/folders"),
            Path("/private/var/folders"),
        ]
        for root in temp_roots:
            if resolved == root or root in resolved.parents:
                return True
    except Exception:  # noqa: BLE001 — classification must never raise
        return False
    return False


# ---------------------------------------------------------------------------
# Data directory resolution (v1.6 centralized + legacy fallback)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Data directory cache — avoids re-running subprocess + glob on every tool call.
# Keyed by resolved project root Path.  Invalidated after init/migration.
# ---------------------------------------------------------------------------
_data_dir_cache: dict[Path, Path] = {}


# ---------------------------------------------------------------------------
# Linked git worktrees: identity and cache locations
# ---------------------------------------------------------------------------
#
# A linked worktree (``git worktree add``) is a second checkout of the SAME
# project. Its memory already routes to the main checkout (storage.paths).
# These helpers give the rebuildable per-checkout state (code graph, semantic
# index) the matching rule, so a worktree never becomes a project directory of
# its own under ``~/.codevira/projects/``:
#
#   <main-key>/graph/fixes.db                    git fix history, shared
#   <main-key>/worktrees/<worktree-key>/graph/   this worktree's code graph
#
# ``CODEVIRA_WORKTREE_ISOLATED=1`` turns it off: the worktree is then its own
# project, exactly as before.

#: Subdirectory of a project's data dir that holds per-worktree caches.
WORKTREE_CACHES_DIRNAME = "worktrees"


def linked_worktree_main(project_root: Path | str) -> Path | None:
    """The main checkout a LINKED worktree belongs to, else ``None``.

    ``None`` for an ordinary checkout, for a worktree whose main checkout is
    gone, and when ``CODEVIRA_WORKTREE_ISOLATED`` is set. Never raises.
    """
    try:
        from mcp_server.storage.paths import _main_worktree_root

        root = Path(project_root).resolve()
        main = _main_worktree_root(root).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    return None if main == root else main


def is_linked_worktree(project_root: Path | str) -> bool:
    """True when ``project_root`` is a linked worktree (never a project itself)."""
    return linked_worktree_main(project_root) is not None


def project_identity_root(project_root: Path | str) -> Path:
    """The path that identifies the PROJECT: the main checkout for a linked
    worktree, ``project_root`` itself otherwise."""
    root = Path(project_root).resolve()
    return linked_worktree_main(root) or root


def worktree_caches_root(main_root: Path | str) -> Path:
    """``~/.codevira/projects/<main-key>/worktrees/`` -- the only place
    per-worktree caches live (and the only place GC may delete from).

    Pure path arithmetic: creates nothing.
    """
    return (
        get_global_home()
        / "projects"
        / _sanitize_path_key(main_root)
        / WORKTREE_CACHES_DIRNAME
    )


def worktree_cache_dir(main_root: Path | str, worktree_root: Path | str) -> Path:
    """The cache dir of one linked worktree. Creates nothing."""
    return worktree_caches_root(main_root) / _sanitize_path_key(worktree_root)


def cache_dir_for_data_dir(data_dir: Path, project_root: Path | None = None) -> Path:
    """The cache dir that goes with an already-resolved ``data_dir``.

    ``data_dir`` itself for an ordinary checkout; the worktree's own directory
    under the main project for a linked worktree. Modules that hold their own
    ``get_data_dir`` reference call this instead of :func:`get_cache_dir`.
    """
    try:
        root = project_root if project_root is not None else get_project_root()
    except (OSError, ValueError):
        return data_dir
    main = linked_worktree_main(root)
    return data_dir if main is None else worktree_cache_dir(main, root)


def get_cache_dir(project_root: Path | None = None) -> Path:
    """Where this checkout's REBUILDABLE state lives (``graph/``, ``codeindex/``).

    The single place that decides it. For an ordinary checkout that is
    :func:`get_data_dir` (unchanged); for a linked worktree it is that
    worktree's own directory under the main project's ``worktrees/``. Creates
    nothing -- callers that write do their own ``mkdir``.
    """
    if project_root is None:
        # get_data_dir() validates the root and refuses a vanished one.
        return cache_dir_for_data_dir(get_data_dir())
    main = linked_worktree_main(project_root)
    if main is not None:
        return worktree_cache_dir(main, project_root)
    # An explicit root: resolve it on its own, not the ambient project's.
    return _resolve_data_dir(Path(project_root).resolve())


def get_graph_dir(project_root: Path | None = None) -> Path:
    """``<cache dir>/graph`` -- code graph, index lock and the like."""
    return get_cache_dir(project_root) / "graph"


def get_codeindex_dir(project_root: Path | None = None) -> Path:
    """``<cache dir>/codeindex`` -- the semantic-search vector index."""
    return get_cache_dir(project_root) / "codeindex"


def fix_history_db_path(project_root: Path | str) -> Path:
    """Where the git fix history lives: shared by a project and its worktrees."""
    return (
        get_global_home()
        / "projects"
        / _sanitize_path_key(project_identity_root(project_root))
        / "graph"
        / "fixes.db"
    )


def invalidate_data_dir_cache(project_root: Path | None = None) -> None:
    """Clear the data-dir cache so the next call re-resolves from disk.

    Call this after codevira init or after a migration completes, when the
    centralized directory has just been created and the cache entry would
    still point to the old (non-existent) default path.

    Args:
        project_root: If given, only invalidate that project's entry.
                      If None, clear the entire cache.
    """
    # Also drop the project-root pin (D000118) so the next get_project_root()
    # re-resolves — init/migration/set_project_dir may have moved the root out
    # from under an earlier pin. (Context-scoped since Phase 31.)
    reset_pinned_root()
    _resolved_start_cache.clear()
    if project_root is None:
        _data_dir_cache.clear()
    else:
        _data_dir_cache.pop(Path(project_root).resolve(), None)


def get_data_dir() -> Path:
    """Return the Codevira data directory for the current project.

    Resolution chain (run once per project root, then cached):
      1. Centralized ~/.codevira/projects/<key>/ if config.yaml exists there
      2. Git remote lookup — finds centralized dir even after directory rename
      3. Legacy <project_root>/.codevira/ if config.yaml exists there
      4. Default to centralized path (new projects land here automatically)

    After the first call for a given project root the result is cached in
    _data_dir_cache.  Subsequent calls are O(1) dict lookups with no I/O.
    Call invalidate_data_dir_cache() after init or migration to force refresh.

    v3.0 hardening (2026-05-23 audit): refuses invalid roots (``$HOME``,
    system top-levels). Pre-fix, this function happily resolved to
    ``~/.codevira/projects/<sanitized-$HOME-key>/`` for an invalid root
    and callers then created ghost dirs there — the v1.8.0 production
    crash class. Now raises ``ValueError`` with the rejection reason
    instead. Callers that need graceful degradation should call
    ``is_invalid_project_root(p)`` first.

    Also raises :class:`ProjectFolderMissingError` (a ``ValueError``) when the
    project root no longer exists on disk.
    """
    project_root = get_project_root()

    rejection = is_invalid_project_root(project_root)
    if rejection:
        raise ValueError(
            f"get_data_dir() refuses invalid project root: {rejection} "
            f"(root resolved to {project_root}). Set CODEVIRA_PROJECT_DIR "
            f"or cd into a real project subdirectory."
        )

    # A vanished root must refuse on EVERY path, including the cached fast path
    # below: a long-lived server pinned to a folder the user has since renamed
    # would otherwise keep handing out the dead key's data dir, and callers
    # would write graph.db / roadmap / logs under it.
    require_project_root(project_root)

    # Fast path — already resolved for this root.
    #
    # v3.7.1: a cached rule-4 result is PROVISIONAL. Rule 4 is "no store exists
    # yet, assume the default centralized path", and that answer goes stale the
    # moment a store actually appears — which routinely happens in ANOTHER
    # process: the MCP server is already running when the user runs
    # `codevira init` in a terminal. Nothing invalidates this process's cache
    # cross-process, so the live server kept writing to a directory the CLI
    # never reads. (opt_in.py deliberately re-reads negatives from disk for the
    # same reason.) That staleness is also what masked today's data-loss bug:
    # a session looked healthy purely because it had resolved before the store
    # moved.
    #
    # Re-checking costs two is_file() calls — the expensive parts of resolution
    # (a git subprocess and a metadata scan) only run if a real store appeared.
    cached = _data_dir_cache.get(project_root)
    if cached is not None:
        if not _is_provisional(project_root, cached):
            return cached
        # A provisional entry means "no store existed when we last looked".
        # Re-check CHEAPLY (two is_file calls) before paying for a full
        # re-resolution: the earlier version re-resolved unconditionally, which
        # meant a `git remote get-url` subprocess (~12ms, 3s timeout) plus a
        # scan of every ~/.codevira/projects/*/metadata.json on EVERY call for
        # any not-yet-initialized project — a permanent 100% cache miss on the
        # hot path, the opposite of what the change claimed.
        # A linked git worktree is not a project of its own: it shares the main
        # checkout's data dir (config, logs, playbooks). Only its rebuildable
        # graph/index caches are per-worktree -- see get_cache_dir().
        identity = project_identity_root(project_root)
        if not _store_appeared(identity):
            return cached
        refreshed = _resolve_data_dir(identity)
        _data_dir_cache[project_root] = refreshed
        return refreshed

    result = _resolve_data_dir(project_identity_root(project_root))
    _data_dir_cache[project_root] = result
    return result


def _is_provisional(project_root: Path, cached: Path) -> bool:
    """True when ``cached`` was a rule-4 guess that may now be wrong.

    A resolution is settled once the directory it points at is a real store
    (has ``config.yaml``). Until then the answer is "nothing exists yet", which
    any other process can invalidate at any moment.
    """
    try:
        # Settled iff the cached location is a real store. Otherwise it was a
        # "nothing exists yet" guess and may need re-resolving, because a store
        # can appear (in-repo or centralized) in another process at any time.
        return not (cached / "config.yaml").is_file()
    except OSError:
        return False


def _store_appeared(project_root: Path) -> bool:
    """Cheap check: has a real store shown up since we guessed?

    Two ``is_file()`` calls, no subprocess and no directory scan — so a
    provisional cache entry costs a couple of stats per call instead of a full
    re-resolution. Only when this returns True do we pay for ``_resolve_data_dir``.
    """
    try:
        key = _sanitize_path_key(project_root)
        if (get_global_home() / "projects" / key / "config.yaml").is_file():
            return True
        return (project_root / ".codevira" / "config.yaml").is_file()
    except OSError:
        return False


def _resolve_data_dir(project_root: Path) -> Path:
    """Perform the actual (potentially slow) data-dir resolution.

    This is the only place that spawns subprocesses or reads metadata files.
    Always call get_data_dir() in production code — it caches this result.
    """
    key = _sanitize_path_key(project_root)
    centralized = get_global_home() / "projects" / key

    # 1. Centralized dir already initialized?
    if (centralized / "config.yaml").is_file():
        return centralized

    # 2. THIS project's own in-repo store, if it was explicitly initialized.
    #
    # v3.7.1: this used to run AFTER the git-remote lookup below, which meant a
    # project with its own `codevira init`-created .codevira/config.yaml could
    # still be routed to a DIFFERENT project's centralized dir whenever the two
    # shared a git remote — i.e. any clone, fork or second checkout of one repo.
    # The consequence is a session reading another project's graph/index, so
    # get_impact / query_graph / search_codebase answer about the wrong code.
    # An explicit local init is the strongest signal of intent we have, so it
    # must outrank a remote match.
    #
    # HONEST CAVEAT (do not repeat the earlier claim that rule 3 still covers
    # renames "for projects with no in-repo marker"): that is FALSE now.
    # Migration became non-destructive in the same release, so
    # <project>/.codevira/config.yaml effectively always survives and this
    # branch nearly always wins — making rule 3 unreachable in practice.
    #
    # The consequence is bounded and non-destructive: after a directory rename
    # the path key changes, so the project resolves to its in-repo store and the
    # code graph/index must be rebuilt (`codevira index`). Memory is unaffected
    # because it lives in the repo and moves with it. The previous centralized
    # dir is left orphaned on disk until `codevira prune --orphans`.
    #
    # Deliberately NOT "fixed" by preferring a remote-matched centralized store
    # here: get_data_dir() returns ONE directory, so doing that would put the
    # graph in one place and the memory in another, which is precisely the
    # split-brain that caused this release's data-loss bug. Rebuilding a
    # derived index is the cheaper, safer trade.
    legacy = project_root / ".codevira"
    if (legacy / "config.yaml").is_file():
        return legacy

    # 3. Git remote lookup — finds a centralized store for a project that has no
    #    in-repo marker at all (see the caveat above: rarely reached today).
    #    _get_git_remote_url() and _find_project_by_git_remote() are the
    #    potentially expensive operations — subprocess + metadata file scan.
    #    They only run once per project root thanks to the cache above.
    remote_url = _get_git_remote_url(project_root)
    if remote_url:
        found = _find_project_by_git_remote(remote_url)
        if found is not None:
            return found

    # 4. Default to centralized path — new project, will be created on init
    return centralized


def get_package_data_dir() -> Path:
    """Return the bundled data directory that ships with the pip package.

    Contains: rules/, agents/, config.example.yaml
    These are read-only assets installed alongside the package.
    """
    return Path(__file__).parent / "data"


#: Relocates the entire global data directory. Honoured by every caller
#: because they all route through :func:`get_global_home`.
#:
#: Added in 4.0 to fix a real defect: ``tests/conftest.py`` isolated the
#: global home with ``monkeypatch.setattr``, which does not cross a process
#: boundary. 18 test files spawn a ``codevira`` subprocess, and every one
#: of them wrote into the developer's REAL ``~/.codevira/global.db`` — 371
#: of 387 rows in the reference machine's registry were pytest temp dirs.
#: An env var is the only isolation a child process inherits.
#:
#: It is also a feature people asked for by working around it: separate
#: profiles, containers with a read-only ``$HOME``, and CI runners that
#: must not share state between jobs.
GLOBAL_HOME_ENV = "CODEVIRA_HOME"


def get_global_home() -> Path:
    """Return the global data directory (``~/.codevira/`` by default).

    ``$CODEVIRA_HOME`` overrides the location entirely. Creates it if
    needed. A blank or unusable override falls back to the default rather
    than raising — this sits under nearly every code path, and a typo in
    an env var should not make the tool unusable.
    """
    override = os.environ.get(GLOBAL_HOME_ENV, "").strip()
    if override:
        try:
            home = Path(override).expanduser()
            home.mkdir(parents=True, exist_ok=True)
            return home
        except OSError as exc:
            logger.warning(
                "%s=%r is not usable (%s); falling back to ~/.codevira",
                GLOBAL_HOME_ENV,
                override,
                exc,
            )
    home = Path.home() / ".codevira"
    home.mkdir(parents=True, exist_ok=True)
    return home


def get_global_db_path() -> Path:
    """Return path to the global SQLite database for cross-project intelligence."""
    return get_global_home() / "global.db"
