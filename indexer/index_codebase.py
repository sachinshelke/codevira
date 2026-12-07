from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
import time
import hashlib
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

from mcp_server import _code_identity
from mcp_server.paths import cache_dir_for_data_dir, get_data_dir, get_project_root
from indexer.exclusions import is_excluded_path, walk_project
from indexer.sqlite_graph import SQLiteGraph

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Global lock — prevents the background watcher and the background full-index
# from rebuilding the index simultaneously. BOTH operations acquire it before
# touching graph.db.
#
# Until 4.0.1 only the full-index side did. The watcher's acquisition sat
# inside a branch that had been dead since v2.2.0, so a mutex documented as
# mutual exclusion was held by exactly one of the two parties. That matters
# because cmd_full_rebuild(full=True) CLEARS the graph before rebuilding, so a
# node the watcher had just added could vanish mid-rebuild, and both writers
# can collide on SQLite's own lock. The v401 import-edge migration calls
# start_background_full_index() at server start, which is precisely when a
# watcher is likely to be live.
#
# Renamed from _chroma_write_lock: the ChromaDB writes it was named for were
# deleted in v2.2.0 and its comment had to apologise for the name.
_index_write_lock = threading.Lock()

# Atomic counters for background indexing progress
_bg_files_indexed: int = 0
_bg_total_files: int = 0
_bg_status: str = "idle"  # idle | running | done | error
_bg_lock = threading.Lock()


# ---------------------------------------------------------------------
# Watcher circuit breaker (Pillar 3.2 of v2.0 master plan)
# ---------------------------------------------------------------------
#
# Until v2.0-rc.1 the background watcher's debounce-triggered reindex
# would log + continue on failure — but with no rate-limiting, a
# persistently-failing reindex (e.g., disk full, permission lost mid-run)
# would burn CPU and crash log space on every file change.
#
# Now: track consecutive failures; open the circuit after a threshold;
# back off exponentially before letting another reindex through. Closed
# circuit + successful reindex resets the counter.

_CIRCUIT_OPEN_THRESHOLD = 3  # consecutive failures before opening
_CIRCUIT_BACKOFF_INITIAL = 60.0  # 1 minute
_CIRCUIT_BACKOFF_CAP = 1800.0  # 30 minutes

# State is per PROJECT: one daemon process serves many, and a project whose
# reindex keeps failing (disk full, permission lost) must not switch off
# every other project's watcher. stdio has exactly one project, keyed ``None``
# (the request ContextVar is never set there), so its behaviour is unchanged.
# Bounded: one small record per project the daemon has served.
_watcher_circuit_lock = threading.Lock()


class _Circuit:
    __slots__ = ("failures", "next_retry_at", "last_error")

    def __init__(self) -> None:
        self.failures = 0
        self.next_retry_at = 0.0
        self.last_error = ""


_circuits: dict[Path | None, _Circuit] = {}


def _circuit() -> _Circuit:
    """This project's breaker state. Call with ``_watcher_circuit_lock`` held."""
    from mcp_server.paths import current_request_project

    key = current_request_project()
    state = _circuits.get(key)
    if state is None:
        state = _circuits[key] = _Circuit()
    return state


def watcher_circuit_status() -> dict:
    """Snapshot of the circuit breaker state for ``codevira doctor`` /
    diagnostics. Always returns a dict; never raises."""
    with _watcher_circuit_lock:
        c = _circuit()
        now = time.time()
        is_open = c.failures >= _CIRCUIT_OPEN_THRESHOLD and now < c.next_retry_at
        return {
            "open": is_open,
            "consecutive_failures": c.failures,
            "seconds_until_retry": max(0.0, c.next_retry_at - now) if is_open else 0.0,
            "last_error": c.last_error,
        }


def _watcher_circuit_should_run() -> bool:
    """Return True if the circuit is closed (or half-open)."""
    with _watcher_circuit_lock:
        c = _circuit()
        if c.failures < _CIRCUIT_OPEN_THRESHOLD:
            return True
        return time.time() >= c.next_retry_at


def _watcher_circuit_record_success() -> None:
    """A successful reindex resets the circuit."""
    with _watcher_circuit_lock:
        c = _circuit()
        c.failures = 0
        c.next_retry_at = 0.0
        c.last_error = ""


def _watcher_circuit_record_failure(err: BaseException) -> None:
    """Increment failure count + compute backoff."""
    with _watcher_circuit_lock:
        c = _circuit()
        c.failures += 1
        c.last_error = f"{type(err).__name__}: {err}"
        if c.failures >= _CIRCUIT_OPEN_THRESHOLD:
            # Geometric backoff: 60s, 120s, 240s, … capped at 30 min.
            extra = c.failures - _CIRCUIT_OPEN_THRESHOLD
            backoff = min(
                _CIRCUIT_BACKOFF_INITIAL * (2**extra),
                _CIRCUIT_BACKOFF_CAP,
            )
            c.next_retry_at = time.time() + backoff


def reset_watcher_circuit() -> None:
    """Tests only; production never calls this."""
    with _watcher_circuit_lock:
        _circuits.clear()


def _project_root() -> Path:
    return get_project_root()


def _cache_dir() -> Path:
    """Where this checkout's rebuildable graph / index live (see paths.get_cache_dir)."""
    return cache_dir_for_data_dir(get_data_dir())


def _index_dir() -> Path:
    # get_data_dir() is cached in paths.py (_data_dir_cache), so this is fast.
    return _cache_dir() / "codeindex"


def _load_config() -> dict:
    """Load .codevira/config.yaml and return the 'project' sub-dict."""
    config_path = get_data_dir() / "config.yaml"
    if config_path.exists():
        try:
            import yaml

            with open(config_path) as f:
                raw = yaml.safe_load(f) or {}
            # config.yaml nests settings under 'project' key
            return raw.get("project", raw)
        except Exception:
            pass
    return {}


def _check_search_deps() -> bool:
    """v2.2.0: ALWAYS False.

    chromadb / sentence-transformers / torch were deleted in v2.2.0
    along with semantic code search (search_codebase). All callers of
    this function already have a graceful-degradation path for the
    False return (graph-only generation); we just lock in that path.

    4.0.1: the indexer no longer consults this — every branch it gated
    was unreachable and has been deleted. Kept because ``list_tools()``
    in mcp_server/server.py still calls it to filter the advertised
    tool surface.
    """
    return False


def _compute_hash(file_path: Path) -> str:
    """SHA-256 of a file. Raises FileNotFoundError if it is gone.

    Shares graph_generator's stat-keyed cache, so an unchanged file is not
    re-read on every rescan.
    """
    from indexer.graph_generator import _file_sha256

    digest = _file_sha256(str(file_path))
    if digest is None:
        if not Path(file_path).exists():
            raise FileNotFoundError(str(file_path))
        hasher = hashlib.sha256()  # unreadable for another reason: surface it
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    return digest


def _warn_zero_chunks(
    watched_dirs: list[str],
    file_extensions: list[str],
    quiet: bool = False,
) -> None:
    """Emit the zero-chunks safety hint to the module logger + stderr.

    **Output goes to stderr, never stdout.** ``cmd_full_rebuild`` is called
    from ``start_background_full_index()`` during auto_init, which runs
    inside the MCP server process. The MCP stdio transport uses
    ``sys.stdout.buffer`` for JSON-RPC — any stdout write from a background
    thread would corrupt the protocol. Using stderr keeps the hint visible
    to humans (CLI, logs) without risking client breakage in stdio mode.

    Single source of truth for the hint text — shared by ``cmd_full_rebuild``
    (when the filtered chunk set is empty) and ``cmd_incremental`` (when a
    project-wide scan finds no files matching the config at all). The logger
    side always fires so background invocations leave a trace; stderr is
    suppressed when ``quiet=True``.
    """
    logger.warning(
        "No files matched your watched_dirs/file_extensions. "
        "watched_dirs=%s file_extensions=%s. Run `codevira configure`.",
        list(watched_dirs),
        list(file_extensions),
    )
    if quiet:
        return
    from rich.console import Console

    c = Console(stderr=True)
    c.print("[yellow]⚠[/yellow]  No files matched your watched_dirs/file_extensions.")
    c.print(f"  watched_dirs:    {list(watched_dirs)}")
    c.print(f"  file_extensions: {list(file_extensions)}")
    c.print(
        "  Run [bold]codevira configure[/bold] to scan your project and pick the right folders."
    )


def _any_files_match(
    watched_dirs: list[str],
    file_extensions: list[str],
    skip_dirs: list[str],
) -> bool:
    """Return True if ≥1 file under watched_dirs has a matching extension.

    2026-05-17 Bug A fix (P6 predictable detection): now delegates to
    ``discover_source_files`` — the same scanner ``configure`` uses.
    Previously this function used a raw ``rglob`` walker that didn't
    respect .gitignore, so configure could find 8 files but
    ``_any_files_match`` could return False, producing the silent
    "0 chunks matched" pattern. Single source of truth now.

    Short-circuits on the first match — cheap even on large trees.
    """
    try:
        from mcp_server.gitignore import discover_source_files

        files = discover_source_files(
            _project_root(),
            config_overrides={
                "watched_dirs": watched_dirs,
                "file_extensions": file_extensions,
                "skip_dirs": skip_dirs,
            },
        )
        return len(files) > 0
    except Exception as exc:
        # P9 graceful degradation: fall back to the old rglob walker so
        # an import error in mcp_server.gitignore doesn't kill the whole
        # indexer. Logged as warning so the issue is visible.
        logger.warning(
            "_any_files_match: discover_source_files failed (%s) — falling back to rglob walker",
            exc,
        )
        root = _project_root()
        for wd in watched_dirs:
            base = root / wd
            if not base.exists():
                continue
            for dirpath, _dirs, filenames in walk_project(root, skip_dirs, start=base):
                for fname in filenames:
                    if os.path.splitext(fname)[1] in file_extensions:
                        return True
        return False


def _iter_source_candidates(
    watch_path: Path, extensions: list[str], skip_dirs: list[str]
) -> Iterator[Path]:
    """Files under ``watch_path`` with a wanted extension.

    Goes through the shared walker, so worktrees and nested checkouts are
    pruned here exactly as in every other enumeration of project source.
    """
    root = _project_root()
    ext_set = set(extensions)
    for dirpath, _dirs, filenames in walk_project(root, skip_dirs, start=watch_path):
        for fname in filenames:
            if os.path.splitext(fname)[1] in ext_set:
                yield Path(dirpath) / fname


def _get_changed_files(db: SQLiteGraph) -> list[tuple[str, str]]:
    changed = []
    seen_paths = set()
    config = _load_config()
    watched_dirs = config.get("watched_dirs", ["src"])
    extensions = config.get("file_extensions", [".py", ".ts", ".tsx", ".go", ".rs"])
    skip_dirs = config.get("skip_dirs", ["node_modules", ".venv", "__pycache__"])

    # Once per pass: resolving the root per file cost 1.5 s on a 6k-file
    # repo, and one query for every stored hash beats one query per file.
    root = _project_root()
    stored = db.get_all_file_hashes()

    for watch_dir in watched_dirs:
        watch_path = root / watch_dir
        if not watch_path.exists():
            continue

        # v1.8.1: per-watch-dir try/except so transient OS errors (EINTR,
        # PermissionError, "directory changed during iteration") don't
        # take down the whole reindex. Per-watch-dir scope matches
        # watchdog.Observer's thread-per-watch model — each parallel
        # watcher thread recovers independently. See crash-log analysis
        # 2026-04-24: 41 InterruptedError crashes in this exact loop.
        try:
            for p in _iter_source_candidates(watch_path, extensions, skip_dirs):
                try:
                    rel_path = str(p.relative_to(root))
                    if rel_path in seen_paths:
                        continue
                    seen_paths.add(rel_path)
                    current_hash = _compute_hash(p)
                    stored_hash = stored.get(rel_path)

                    if current_hash != stored_hash:
                        changed.append((rel_path, current_hash))
                except FileNotFoundError:
                    # The file went away between rglob() and the hash. That is
                    # ORDINARY on any project with a build directory — Next.js
                    # .next/standalone, webpack chunks, temp fixtures — not a
                    # fault. Skip it; the next scan picks it up if it returns.
                    #
                    # This used to go to safe_log_crash, which meant a normal
                    # working day wrote dozens of entries into crashes.log. It
                    # cost twice: the G4 release gate is "crash log clean", so
                    # no project with a build dir could ever pass it, and a
                    # real crash landed in a file already full of non-crashes.
                    logger.debug("skipping vanished file during scan: %s", p)
                except Exception as e:
                    # Anything else IS unexpected — keep it visible.
                    from mcp_server._safe_crash import safe_log_crash

                    safe_log_crash(e, context="get_changed_files: hash check")
        except (OSError, RuntimeError) as e:
            # OSError covers InterruptedError (EINTR), PermissionError, etc.
            # RuntimeError covers "directory changed during iteration".
            logger.warning(
                "Skipping watch_dir %s due to filesystem error: %s",
                watch_dir,
                e,
            )
            from mcp_server._safe_crash import safe_log_crash

            safe_log_crash(
                e, context=f"_get_changed_files: walk of {watch_dir} aborted"
            )
            continue

    return changed


def _get_requested_files(file_paths: list[str]) -> list[tuple[str, str]]:
    requested = []
    seen_paths = set()
    config = _load_config()
    extensions = config.get("file_extensions", [".py", ".ts", ".tsx", ".go", ".rs"])
    skip_dirs = config.get("skip_dirs", ["node_modules", ".venv", "__pycache__"])

    for raw_path in file_paths:
        candidate = Path(raw_path)
        abs_path = candidate if candidate.is_absolute() else _project_root() / candidate

        try:
            rel_path = str(abs_path.resolve().relative_to(_project_root()))
        except ValueError:
            continue

        if rel_path in seen_paths:
            continue
        if not abs_path.exists() or not abs_path.is_file():
            continue
        if abs_path.suffix not in extensions:
            continue
        if any(skip in abs_path.parts for skip in skip_dirs):
            continue
        if is_excluded_path(_project_root(), abs_path, skip_dirs):
            continue

        seen_paths.add(rel_path)
        requested.append((rel_path, _compute_hash(abs_path)))

    return requested


def _print_decisions(console, result: dict, verbose: bool) -> None:
    """Render the per-file decisions behind ``index --verbose``.

    Gates on ``verbose`` itself rather than trusting the result to be empty
    when nobody asked. The walker only fills ``decisions`` when told to, so
    those two conditions agree today — but a helper that prints whatever it
    is handed will leak the moment some other caller passes a populated
    result, and that leak lands on stdout. ``console`` already carries
    ``quiet``, which is what keeps a background rebuild out of a live stdio
    JSON-RPC stream.
    """
    if not verbose:
        return
    for d in result.get("decisions") or []:
        if d["verdict"] == "indexed":
            console.print(f"  [green]+[/green] {d['path']}")
        else:
            console.print(f"  [dim]-[/dim] {d['path']}  [dim]{d['reason']}[/dim]")
    excluded = result.get("excluded_dirs") or {}
    for name, count in sorted(excluded.items(), key=lambda kv: -kv[1]):
        console.print(
            f"  [dim]-[/dim] {count:,} file(s)  [dim]excluded directory: {name}[/dim]"
        )


#: How often a process waiting for another one's reindex looks again.
_INDEX_LOCK_POLL_SECONDS = 0.1


_project_index_locks: dict[Path, threading.Lock] = {}
_project_index_locks_guard = threading.Lock()


def _in_process_index_lock() -> threading.Lock:
    """The in-process half of :func:`index_write_guard`.

    stdio: the one global lock, exactly as before. Daemon: one lock PER PROJECT,
    so a long rebuild of project A cannot make project B's watcher wait (the
    cross-process file lock is already per project).
    """
    from mcp_server.paths import current_request_project

    root = current_request_project()
    if root is None:
        return _index_write_lock
    with _project_index_locks_guard:
        lock = _project_index_locks.get(root)
        if lock is None:
            lock = _project_index_locks[root] = threading.Lock()
        return lock


@contextlib.contextmanager
def index_write_guard(timeout: float | None = None) -> Iterator[bool]:
    """Hold the right to write this project's graph.db.

    ``_index_write_lock`` covers one process. Every MCP server, CLI call and
    post-commit hook on a project is another one, and without this they met
    inside SQLite, waiting out its 30 s busy timeout and then failing with
    "database is locked" (issue #19). The file lock is released by the OS if
    its holder dies.

    Degrades to the in-process lock alone where file locking is unavailable
    (Windows, some network filesystems, an unwritable or unresolvable data
    dir): the reindex itself reports those, and SQLite still arbitrates.

    Args:
        timeout: give up waiting for another process after this many seconds.
            None waits as long as it takes.

    Yields:
        False only when ``timeout`` expired; the body then runs WITHOUT the
        cross-process lock and must decide what to do about that.
    """
    with _in_process_index_lock():
        fd = _open_index_lock()
        if fd is None:
            yield True
            return
        try:
            yield _take_index_lock(fd, timeout)
        finally:
            os.close(fd)  # also releases the lock


def _open_index_lock() -> int | None:
    """Open this project's index lock file, or None if it can't be locked."""
    if fcntl is None:
        return None
    try:
        path = _cache_dir() / "graph" / "index.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except (OSError, ValueError) as exc:
        _watcher_logger.debug("index lock unavailable: %s", exc)
        return None


def _take_index_lock(fd: int, timeout: float | None) -> bool:
    """Wait for the lock. False only if ``timeout`` ran out."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(_INDEX_LOCK_POLL_SECONDS)
        except OSError as exc:  # this filesystem can't lock
            _watcher_logger.debug("index lock unsupported: %s", exc)
            return True


def _locked_incremental(
    quiet: bool, should_run: Callable[[], bool] | None = None
) -> bool:
    """Run an incremental reindex under the index write lock.

    The watcher calls this rather than ``cmd_incremental`` directly so the
    acquisition is a module-level, testable step instead of a line buried in a
    closure inside ``start_background_watcher``. ``cmd_incremental`` does not
    take the lock itself, so there is no re-entrancy here.

    ``should_run`` is asked once the lock is held: waiting for it can take
    minutes, and the answer from before the wait may no longer be true.

    Returns whether the reindex ran.
    """
    with index_write_guard():
        if should_run is not None and not should_run():
            return False
        cmd_incremental(quiet=quiet)
        return True


def cmd_full_rebuild(verbose: bool = False, quiet: bool = False):
    """Full rebuild from scratch.

    Args:
        verbose: emit one line per file — matched, or skipped with the
                 reason — so a silent 0-node index can be diagnosed. This
                 originally lived in the chunk/embed block below the
                 ``_check_search_deps()`` early return, so it did nothing from
                 v2.2.0 until 4.0.1 re-implemented it against the graph
                 walker, which is the only place that knows WHY a file was
                 passed over. Suppressed by ``quiet`` (see below).
        quiet: suppress ALL console output. Required for background /
               in-process invocations — see below.

    ``quiet`` exists for the same reason ``cmd_incremental`` has it:
    ``start_background_full_index()`` runs this function on a daemon thread
    inside the MCP server process, where ``sys.stdout`` is the JSON-RPC
    transport. Every rich write here (progress bars AND the completion
    lines) would land mid-protocol and corrupt the stream — the rule
    ``_warn_zero_chunks`` already documents. ``start_background_watcher``
    passes ``quiet=True`` into ``cmd_incremental`` for exactly this;
    ``cmd_full_rebuild`` had no such switch, so its output escaped.
    Completion is still logged, so a quiet background run is observable.

    Found 2026-08-01: the "✓ Graph built: N nodes" line surfacing on stdout
    during an unrelated test (a leftover daemon thread), which is the same
    write that corrupts a live stdio client.
    """
    from indexer.graph_generator import generate_graph_sqlite
    from rich.console import Console

    console = Console(quiet=quiet)
    _index_dir().mkdir(parents=True, exist_ok=True)
    db = SQLiteGraph(_cache_dir() / "graph" / "graph.db")

    # Graph-only is the ONLY mode since v2.2.0 — semantic code search
    # (chromadb / torch / sentence-transformers) was removed and is on
    # hold (D0000PV / D0000XY). There is nothing to "reinstall", so the
    # old "Semantic search unavailable — reinstall codevira" notice
    # (printed on every index, pointing at a fix that does nothing) is
    # dropped. The "Graph built" line below is the real, complete result.
    #
    # 4.0.1: this used to sit inside `if not _check_search_deps():`, whose
    # test has been constant-False since v2.2.0. The branch is unwrapped and
    # the ~180 lines of chunk/embed code it shadowed are deleted.

    # full=True so `index --full` truly rebuilds (clears the graph first);
    # the reported count is then the real graph total, not "0 new nodes".
    result = generate_graph_sqlite(
        str(_project_root()),
        str(_cache_dir() / "graph" / "graph.db"),
        full=True,
        collect_decisions=verbose and not quiet,
    )
    _print_decisions(console, result, verbose)
    # Hashes after the graph commit, same invariant as cmd_incremental. They
    # let the next incremental pass skip every file this rebuild just parsed.
    db.update_file_hashes(result.get("file_hashes") or {})
    db.delete_file_hashes(result.get("removed_paths") or [])
    logger.info(
        "Full rebuild (graph-only) complete: %s nodes, %s edges.",
        result.get("nodes_total", 0),
        result.get("edges_added", 0),
    )
    console.print(
        f"[green]✓[/green] Graph built: {result.get('nodes_total', 0)} nodes, "
        f"{result.get('edges_added', 0)} edges."
    )
    db.close()


def _graph_has_stale_rows(db: SQLiteGraph) -> bool:
    """True if the graph holds a file node the walker no longer yields.

    Cheap: one directory walk (stat only, pruned like every other walk) and
    one query, no hashing and no parsing.
    """
    from indexer.graph_generator import walk_source_files
    from indexer.treesitter_parser import EXTENSION_MAP

    rows = db.conn.execute("SELECT file_path FROM nodes WHERE kind = 'file'").fetchall()
    if not rows:
        return False
    current = set(
        walk_source_files(str(_project_root()), list(EXTENSION_MAP) + [".py"])
    )
    return any(r["file_path"] not in current for r in rows)


def _run_graph_pass(
    db: SQLiteGraph,
    force_paths: list[str],
    quiet: bool,
    verbose: bool,
    console,
    known_hashes: dict[str, str] | None = None,
) -> dict:
    """One incremental graph update, then (and only then) the hashes.

    Hashes LAST: they are what says a file is indexed. Written first, a
    failed graph update left the file looking up to date for ever after.
    The graph pass is one transaction, so by the time the hashes are
    written the graph has committed.
    """
    from indexer.graph_generator import generate_graph_sqlite

    result = generate_graph_sqlite(
        str(_project_root()),
        str(db.db_path),
        collect_decisions=verbose and not quiet,
        force_paths=force_paths,
    )
    _print_decisions(console, result, verbose)
    hashes = dict(known_hashes or {})
    hashes.update(result.get("file_hashes") or {})
    db.update_file_hashes(hashes)
    db.delete_file_hashes(result.get("removed_paths") or [])
    return result


def cmd_incremental(
    quiet: bool = False, file_paths: list[str] | None = None, verbose: bool = False
):
    """Incremental update.

    Args:
        quiet: suppress all output (git hook usage).
        file_paths: list of paths to re-index (caller-scoped). If None,
                    scans the whole project for changed files.
        verbose: emit one line per file — matched, or skipped with the
                 reason. Wired in 4.0.1; this function had never referenced
                 the parameter it accepted.
    """
    from rich.console import Console

    console = Console(quiet=quiet)

    # NO RESOLVABLE PROJECT — degrade, do not crash.
    #
    # The background watcher calls this on a timer, independent of any tool
    # call. An unpinned server (Claude Desktop's single dynamic entry: args
    # [], no cwd) runs at `/`, so get_data_dir() refuses the root and this
    # raised — into a thread whose caller writes it to the crash log. That is
    # exactly what made log retention emit 39 false crash entries over three
    # weeks before d8635b5. `cmd_status` above already guards this, for the
    # same stated reason; the incremental path did not.
    #
    # Only the unresolvable-root ValueError is caught. A genuine failure still
    # propagates, so a real indexing break keeps reaching the crash log.
    try:
        graph_dir = _cache_dir() / "graph"
    except ValueError as exc:
        console.print(f"  Not initialized — {exc}")
        return

    db = SQLiteGraph(graph_dir / "graph.db")
    explicit_files = file_paths or []
    changed_items = (
        _get_requested_files(explicit_files)
        if explicit_files
        else _get_changed_files(db)
    )

    drift_result = None
    if not changed_items and not explicit_files:
        # Nothing changed in the watched dirs, but the graph can still hold
        # rows that must go: a file deleted since the last pass, or a
        # directory that is now excluded (a worktree, a nested checkout).
        # Purging them is part of "the next index pass".
        if _graph_has_stale_rows(db):
            drift_result = _run_graph_pass(db, [], quiet, verbose, console)

    if drift_result is not None:
        db.close()
        return 0

    if not changed_items:
        if explicit_files:
            # Caller-scoped incremental — zero matches is the caller's business,
            # not misconfiguration. Do NOT fire the zero-chunks hint.
            console.print("[green]✓[/green] No matching files found to re-index.")
        else:
            # Project-wide incremental scan: three distinct states must be
            # distinguished (Bug B, P1 fix — "up to date" was a lie when
            # the graph was empty):
            #
            #   1. Graph empty + config matches files →
            #      "graph not built yet, run `codevira index --full`"
            #   2. Graph empty + config matches nothing →
            #      _warn_zero_chunks (config misconfigured)
            #   3. Graph populated + nothing changed → "up to date"  (truthful)
            #
            # The old code conflated (1) with (3), telling users they were
            # "up to date" when nothing had ever been indexed.
            config = _load_config()
            wd = config.get("watched_dirs", ["src"])
            exts = config.get("file_extensions", [".py", ".ts", ".tsx", ".go", ".rs"])
            skip = config.get("skip_dirs", ["node_modules", ".venv", "__pycache__"])
            config_matches = _any_files_match(wd, exts, skip)
            # Cheap graph-empty probe: count nodes via the graph DB.
            try:
                graph_node_count = (
                    db.count_nodes() if hasattr(db, "count_nodes") else None
                )
            except Exception:
                graph_node_count = None
            if graph_node_count == 0:
                if config_matches:
                    # State 1: config is fine but nothing has been indexed yet.
                    console.print(
                        "[yellow]⚠[/yellow]  Graph has 0 nodes but config matches files on disk."
                    )
                    console.print(
                        "  This project hasn't been indexed yet (or the graph was wiped)."
                    )
                    console.print("  Fix: run [bold]codevira index --full[/bold]")
                else:
                    # State 2: misconfigured.
                    _warn_zero_chunks(wd, exts, quiet=quiet)
            elif not config_matches:
                # Edge case: graph populated, but current config now matches
                # nothing (user trimmed watched_dirs to a dir that's empty).
                # Warn the user — they likely want to fix configure.
                _warn_zero_chunks(wd, exts, quiet=quiet)
            else:
                # State 3: legitimate steady-state.
                console.print("[green]✓[/green] No files changed. Index is up to date.")
        db.close()
        return 0

    file_label = "requested file(s)" if explicit_files else "changed file(s)"
    console.print(
        f"[bold cyan]Incremental update:[/bold cyan] {len(changed_items)} {file_label}"
    )

    # Graph-only: update file hashes, then regenerate the graph. Until 4.0.1
    # this was the `else` of `if collection is not None:`, where `collection`
    # could only ever be None — the branch that assigned it was gated on
    # `_check_search_deps()`, constant-False since v2.2.0. Both the gate and
    # the ~100-line Chroma delete/add loop (with its per-file circuit
    # breaker) are deleted; this was always the path that actually ran.
    # Hashes LAST: they are what says a file is indexed. Written first, a
    # failed graph update left the file looking up to date for ever after.
    _run_graph_pass(
        db,
        [fpath for fpath, _ in changed_items],
        quiet,
        verbose,
        console,
        known_hashes=dict(changed_items),
    )

    db.close()
    return 0


_watcher_logger = logging.getLogger("codevira.watcher")

# Debounce delay: how long to wait after the last file change before reindexing.
# This prevents rapid saves (auto-formatters, IDE auto-save) from triggering
# dozens of reindex cycles.
DEBOUNCE_SECONDS = 2.0


WATCHER_THREAD_NAME = "codevira-watcher-reindex"


class ReindexCoalescer:
    """Turn any number of file events into at most one reindex at a time.

    At any moment there is at most one timer waiting OR one reindex running,
    never a queue. A request that arrives mid-run is remembered as one more
    pass, because a file saved after the run scanned it would otherwise be
    missed.

    Cancelling a timer cannot give this guarantee on its own: cancel() does
    nothing once the timer has fired, which is how saves used to stack up
    threads behind a slow reindex (issue #19).
    """

    def __init__(self, quiet: bool) -> None:
        self._quiet = quiet
        # The project this watcher belongs to. Timers fire on fresh threads
        # (and watchdog calls request() from its own), neither of which carries
        # the request that started the watcher, so the root is captured here
        # and re-bound around every run. None in stdio: nothing changes there.
        from mcp_server.paths import current_request_project

        self._root = current_request_project()
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._running = False
        self._again = False

    def request(self) -> None:
        """Ask for a reindex once the files have been quiet for a moment."""
        with self._lock:
            if self._running:
                self._again = True
            else:
                self._arm(DEBOUNCE_SECONDS)

    def cancel(self) -> None:
        """Drop the pending pass, if any. A running one finishes."""
        with self._lock:
            self._again = False
            if self._timer is not None:
                self._timer.cancel()

    def _arm(self, delay: float) -> None:
        """(Re)start the one timer. Call with ``_lock`` held."""
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(delay, self._run_bound)
        self._timer.name = WATCHER_THREAD_NAME
        self._timer.daemon = True
        self._timer.start()

    def _run_bound(self) -> None:
        """Timer entry point: run one pass bound to this watcher's project."""
        if self._root is None:
            self._run()
            return
        from mcp_server.paths import bound_project

        with bound_project(self._root):
            self._run()

    def _run(self) -> None:
        with self._lock:
            if self._running:  # this timer fired before it could be cancelled
                self._again = True
                return
            self._running = True
            self._again = False
        retry_in: float | None = None
        try:
            retry_in = self._reindex()
        finally:
            with self._lock:
                self._running = False
                if retry_in is not None:
                    self._arm(max(retry_in, DEBOUNCE_SECONDS))
                elif self._again:
                    self._arm(DEBOUNCE_SECONDS)

    def _reindex(self) -> float | None:
        """Reindex once.

        Returns seconds until it is worth trying again when the circuit breaker
        refused, so the change that asked is not lost; otherwise None.
        """
        if _code_identity.replaced():
            # Codevira was reinstalled under this process: indexing now would
            # run new modules against old ones already in memory.
            if not getattr(self, "_told_upgraded", False):
                self._told_upgraded = True
                _watcher_logger.warning(
                    "codevira was upgraded while this server ran; background "
                    "reindex stopped until your AI tool restarts it"
                )
            return None
        try:
            if _watcher_circuit_should_run():
                _watcher_logger.debug(
                    "File change detected — running incremental reindex"
                )
                # Blocking on the lock is deliberate: skipping would drop the
                # change. Only this one thread ever waits here.
                if _locked_incremental(self._quiet, _watcher_circuit_should_run):
                    _watcher_logger.debug("Incremental reindex complete")
                    _watcher_circuit_record_success()
                    return None
            status = watcher_circuit_status()
            _watcher_logger.warning(
                "Background watcher circuit OPEN (%d failures, "
                "%.0fs until retry); skipping reindex.",
                status["consecutive_failures"],
                status["seconds_until_retry"],
            )
            return float(status["seconds_until_retry"])
        except Exception as e:  # noqa: BLE001 — a watcher must outlive one failure
            _watcher_circuit_record_failure(e)
            status = watcher_circuit_status()
            if status["open"]:
                _watcher_logger.warning(
                    "Background reindex failed (failure #%d): %s — "
                    "circuit OPEN; backing off %.0fs",
                    status["consecutive_failures"],
                    e,
                    status["seconds_until_retry"],
                )
            else:
                _watcher_logger.warning(
                    "Background reindex failed (failure #%d): %s",
                    status["consecutive_failures"],
                    e,
                )
            from mcp_server._safe_crash import safe_log_crash

            safe_log_crash(e, context="background watcher: incremental reindex")
            return None


def start_background_watcher(quiet: bool = True):
    """
    Start a non-blocking file watcher that auto-reindexes on source changes.

    Returns the watchdog Observer (already started) so the caller can stop it
    later if needed.  The watcher uses a debounce timer: after the last file
    event, it waits DEBOUNCE_SECONDS before running cmd_incremental().

    Called automatically by the MCP server on startup.

    v1.8.1: refuses to start when project_root is $HOME or a system top-level.
    Defense-in-depth — server.main() / run_http_server() / cmd_serve all
    pre-check this, but a programmatic caller (test harness, third-party
    integration) could bypass them. Without this guard, the watcher would
    walk ~/Library/Group Containers/... and crash on EINTR — exactly the
    v1.8.0 production failure mode.
    """
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
    from mcp_server.paths import is_invalid_project_root

    # Resolve once, here, where the project is bound. Watchdog delivers events
    # on its own threads, which in the shared daemon carry no request context,
    # so resolving inside the handler raised ProjectNotBoundError on every save.
    root = _project_root()
    rejection = is_invalid_project_root(root)
    if rejection:
        _watcher_logger.warning(
            "Background watcher refusing to start: %s",
            rejection,
        )
        # Return None — callers that store the observer for later .stop()
        # must handle None (server.main does: `if watcher is not None`).
        return None

    config = _load_config()
    watched_dirs = config.get("watched_dirs", ["src"])
    extensions = config.get("file_extensions", [".py", ".ts", ".tsx", ".go", ".rs"])
    skip_dirs = config.get("skip_dirs", ["node_modules", ".venv", "__pycache__"])

    coalescer = ReindexCoalescer(quiet)

    class DebouncedHandler(FileSystemEventHandler):
        def _schedule_reindex(self, src_path: str):
            abs_path = Path(src_path)
            if not any(abs_path.suffix == ext for ext in extensions):
                return
            if any(skip in abs_path.parts for skip in skip_dirs):
                return
            # A save inside a worktree or nested checkout is not this
            # project's change.
            if is_excluded_path(root, abs_path, skip_dirs):
                return
            coalescer.request()

        def on_modified(self, event):
            if not event.is_directory:
                self._schedule_reindex(event.src_path)

        def on_created(self, event):
            if not event.is_directory:
                self._schedule_reindex(event.src_path)

        def on_deleted(self, event):
            if not event.is_directory:
                self._schedule_reindex(event.src_path)

    observer = Observer()
    observer.daemon = True
    # Kept so stop_background_watcher() can cancel a pending reindex too.
    observer.codevira_coalescer = coalescer  # type: ignore[attr-defined]
    handler = DebouncedHandler()

    scheduled = 0
    for wd in watched_dirs:
        path = root / wd
        if path.exists():
            observer.schedule(handler, str(path), recursive=True)
            scheduled += 1

    if scheduled > 0:
        observer.start()
        _watcher_logger.info(
            "Background watcher started — monitoring %d dir(s): %s",
            scheduled,
            ", ".join(watched_dirs),
        )
    else:
        _watcher_logger.warning("No valid watched_dirs found — watcher not started")

    return observer


def stop_background_watcher(observer) -> None:
    """Stop a watcher from :func:`start_background_watcher`, pending pass included.

    ``observer.stop()`` alone leaves a debounce timer that can still fire and
    reindex after the watcher is gone. The shared daemon stops idle watchers
    and starts them again on demand, so a leftover timer would be a reindex
    nobody asked for. Never raises.
    """
    if observer is None:
        return
    try:
        coalescer = getattr(observer, "codevira_coalescer", None)
        if coalescer is not None:
            coalescer.cancel()
        observer.stop()
        observer.join(timeout=2.0)
    except Exception as exc:  # noqa: BLE001 — shutdown must not raise
        _watcher_logger.debug("stop_background_watcher: %s", exc)


def cmd_watch():
    """Blocking CLI mode: start watcher and keep the process alive."""
    config = _load_config()
    watched_dirs = config.get("watched_dirs", ["src"])
    print(f"Watching for changes in: {', '.join(watched_dirs)}...")
    print("Press Ctrl+C to stop.\n")

    observer = start_background_watcher(quiet=False)
    if observer is None:
        # v1.8.1: start_background_watcher refused (project_root invalid).
        # The warning has already been logged; print a parallel CLI message
        # and exit cleanly so the user sees something on the terminal.
        print(
            "Watcher refused to start: project root is invalid. "
            "cd into a real project and re-run.",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()


def get_indexing_status() -> dict:
    """Return the current background indexing progress. Thread-safe."""
    with _bg_lock:
        return {
            "status": _bg_status,
            "files_indexed": _bg_files_indexed,
            "total_files": _bg_total_files,
        }


def start_background_full_index(callback=None) -> "threading.Thread":
    """Start a full index rebuild in a background daemon thread.

    This is used by auto_init.py to build the index without blocking tool calls.
    Holds ``index_write_guard`` for the whole rebuild, so a watcher-driven
    incremental, in this process or another, cannot interleave with it.

    Args:
        callback: Optional callable invoked when indexing completes.
                  Called with (status: str) where status is 'done' or 'error'.

    Returns:
        The started Thread object.
    """
    global _bg_status, _bg_files_indexed, _bg_total_files

    def _run():
        global _bg_status, _bg_files_indexed, _bg_total_files
        with _bg_lock:
            _bg_status = "running"
            _bg_files_indexed = 0
            _bg_total_files = 0

        try:
            with index_write_guard():
                # quiet=True: this thread lives inside the MCP server process,
                # where stdout is the JSON-RPC transport. See cmd_full_rebuild.
                cmd_full_rebuild(quiet=True)
            with _bg_lock:
                _bg_status = "done"
        except Exception as e:
            with _bg_lock:
                _bg_status = "error"
            _watcher_logger.error("Background full-index failed: %s", e)
            from mcp_server._safe_crash import safe_log_crash

            safe_log_crash(e, context="background full-index")
        finally:
            if callback is not None:
                try:
                    callback(_bg_status)
                except Exception:
                    pass

    # A new thread starts with an empty context; carry the request's project
    # (daemon) so cmd_full_rebuild indexes the right one. No-op in stdio.
    from mcp_server.paths import with_current_project

    t = threading.Thread(
        target=with_current_project(_run), daemon=True, name="codevira-bg-index"
    )
    t.start()
    return t


def _status_entity_counts(db) -> dict[str, int]:
    """Activity-bearing counts for `codevira status` (3.5.1).

    Graph nodes are a flat file count that barely moves while you edit
    existing files; these extra counts reflect actual progress — symbols
    (functions/classes) and edges shift as you change code, and decisions
    track codevira usage. Each query is defensive (0 on any error) so status
    never crashes on a partial / schema-drifted graph.

    Returns a dict with int keys: nodes, symbols, edges, decisions.
    """

    def _c(sql: str) -> int:
        try:
            return int(db.conn.execute(sql).fetchone()[0])
        except Exception:
            return 0

    counts = {
        "nodes": _c("SELECT COUNT(*) FROM nodes"),
        "symbols": _c("SELECT COUNT(*) FROM symbols"),
        "edges": _c("SELECT COUNT(*) FROM edges"),
        "decisions": 0,
    }
    try:
        from mcp_server.storage import decisions_store

        counts["decisions"] = int(decisions_store.list_all(limit=1).get("total", 0))
    except Exception:
        counts["decisions"] = 0
    return counts


def cmd_status(check_stale: bool = False, show_global: bool = False):
    """Print index health summary.

    Fast by default (~100ms): queries SQLite counts only, skips ChromaDB
    embedding-function init and file-hash walk.

    Args:
        check_stale: Scan all source files and count how many have changed
                     since last index (slow: O(n) SHA256 hashes).
        show_global: Add a panel showing cross-project intelligence stats
                     and the macOS launchd service status (if running).
    """
    # v3.0 hardening: get_data_dir now refuses invalid roots ($HOME, system
    # tops). `codevira status` is documented as "works anywhere", so degrade
    # gracefully instead of crashing.
    try:
        graph_db_path = _cache_dir() / "graph" / "graph.db"
    except ValueError as e:
        print(f"  Not initialized — {e}")
        return

    # Fast path: project has no local index yet. Skip rich/sqlite/chromadb imports
    # entirely and print a plain-text one-liner.
    # P0-2 (rc.5): if the project IS registered in global.db (visible to the
    # cross-project layer), say so explicitly instead of "Not initialized" —
    # the latter was a lie for projects that had been registered via auto-init
    # without an in-progress local index build.
    if not graph_db_path.exists():
        registered_msg: str | None = None
        try:
            from mcp_server.paths import get_project_root, get_global_db_path
            import sqlite3 as _sqlite3

            project_root = get_project_root()
            db_path = get_global_db_path()
            if db_path.is_file():
                _conn = _sqlite3.connect(str(db_path))
                row = _conn.execute(
                    "SELECT name, last_synced_at FROM projects WHERE path = ?",
                    (str(project_root),),
                ).fetchone()
                _conn.close()
                if row:
                    registered_msg = (
                        f"  Codevira — Registered ({row[0]}) but no local index yet"
                    )
        except Exception:
            pass

        print()
        if registered_msg:
            print(registered_msg)
            print("  " + "─" * 44)
            print()
            print("  This project is in ~/.codevira/global.db but the local")
            print("  graph + semantic index haven't been built yet.")
            print("  Run `codevira index` to build them now.")
        else:
            print("  Codevira — Not initialized for this project")
            print("  " + "─" * 44)
            print()
            print("  Run `codevira init` to initialize, or use this project")
            print("  in an AI tool — auto-init triggers on first MCP tool call.")
        print()
        if show_global:
            from rich.console import Console
            from rich.table import Table
            from rich.panel import Panel

            _print_global_status(Console(), Table, Panel)
        return

    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel

    console = Console()
    db = SQLiteGraph(graph_db_path)

    # Activity-bearing counts so `status` reflects progress, not just a flat
    # file count: symbols (functions/classes) and edges move as you edit;
    # decisions track codevira usage. Single source of truth in
    # _status_entity_counts (testable without rendering). (3.5.1)
    counts = _status_entity_counts(db)
    nodes = counts["nodes"]  # also referenced by the explanation logic below

    # v2.2.0: ChromaDB / sentence-transformers / torch were deleted in
    # Phase E. There is no semantic chunk count to display. `chunk_count`
    # is retained at 0 because the explanation branches below still
    # reference it for backwards-compatible message logic.
    chunk_count = 0

    table = Table(show_header=False, box=None)
    table.add_row("[cyan]Graph Nodes:[/cyan]", str(counts["nodes"]))
    table.add_row("[cyan]Symbols:[/cyan]", str(counts["symbols"]))
    table.add_row("[cyan]Edges:[/cyan]", str(counts["edges"]))
    table.add_row("[cyan]Decisions:[/cyan]", str(counts["decisions"]))
    # v2.2.0: ChromaDB / semantic code search was removed entirely
    # (Phase E). The "ChromaDB Chunks" / "Semantic Search" row is no
    # longer meaningful; the code graph IS the search surface now.
    # `chunk_count` is retained at 0 because the explanation logic
    # below still references it.

    # Stale file scan is slow (SHA256 every source file) — only run on demand
    if check_stale:
        stale_files = _get_changed_files(db)
        table.add_row("[cyan]Outdated Files:[/cyan]", str(len(stale_files)))
    else:
        table.add_row(
            "[cyan]Outdated Files:[/cyan]", "[dim]run with --check-stale[/dim]"
        )

    panel = Panel(
        table,
        title="[bold green]Codevira Index Status[/bold green]",
        expand=False,
        border_style="green",
    )
    console.print(panel)

    # 2026-05-17 Bug C fix (P1 + P10): when graph.db exists but is empty,
    # status was showing "Graph Nodes: 0 / Chunks: 0" with no actionable
    # signal — a silent failure. Now distinguishes three states (mirrors
    # the cmd_incremental fix for Bug B):
    #   1. Graph populated → legitimate steady-state, just show the table
    #   2. Graph empty + config matches files → "never indexed, run --full"
    #   3. Graph empty + config matches nothing → fire misconfig hint
    #
    # 2026-05-17 follow-up: extended to nodes == 0 even when chunks > 0.
    # The Bug E markdown chunker means a docs-only project can have
    # semantic chunks (markdown sections) yet zero graph nodes (no parseable
    # code). The old `nodes == 0 AND chunks == 0` predicate left that
    # state silent again — caught by the e2e gauntlet's
    # test_status_reflects_reality[docs_only].
    if nodes == 0:
        try:
            config = _load_config()
            wd = config.get("watched_dirs", ["src"])
            exts = config.get("file_extensions", [".py", ".ts", ".tsx", ".go", ".rs"])
            skip = config.get("skip_dirs", ["node_modules", ".venv", "__pycache__"])
            config_matches = _any_files_match(wd, exts, skip)
        except Exception:
            # P9 (graceful): if config load fails, fall back to generic warning
            config_matches = None

        if config_matches is True:
            # State 2: project has matching files but graph is empty.
            # Two sub-cases: chunks==0 (never indexed) vs chunks>0 (only
            # docs / non-parseable files; graph empty by design).
            console.print()
            if chunk_count == 0:
                console.print(
                    "[yellow]⚠[/yellow]  Graph is empty. Either this project "
                    "hasn't been indexed yet, OR it has no parseable source "
                    "code in the configured extensions."
                )
                console.print(
                    "  codevira indexes code, not documentation — "
                    "markdown / YAML / text files don't produce graph nodes."
                )
                console.print(
                    "  Fix (if you expected nodes): run [bold]codevira index "
                    "--full[/bold] and check the per-file decisions."
                )
            else:
                # chunks exist (markdown/text) but no graph nodes — common
                # for docs-only repos. Explain so the user knows it's
                # not a bug.
                console.print(
                    "[yellow]⚠[/yellow]  Graph has 0 nodes "
                    f"(but {chunk_count} semantic chunks indexed)."
                )
                console.print(
                    "  This project may have no parseable source code — "
                    "only docs / configs were indexed. Semantic search works; "
                    "the symbol-level graph stays empty by design."
                )
                console.print(
                    "  If you expected graph nodes (e.g. Python files), run "
                    "[bold]codevira index --verbose --full[/bold] to see "
                    "per-file decisions."
                )
        elif config_matches is False:
            # State 3: config matches nothing — same hint as cmd_incremental.
            # We can't call _warn_zero_chunks here because it writes to
            # stderr; the user invoked `status` interactively and wants
            # the hint on stdout next to the table.
            console.print()
            console.print(
                "[yellow]⚠[/yellow]  Graph and semantic index are empty AND "
                "your config matches NO files on disk."
            )
            console.print(f"  watched_dirs:    {list(wd)}")
            console.print(f"  file_extensions: {list(exts)}")
            console.print(
                "  Fix: run [bold]codevira configure[/bold] to pick the right folders"
            )
        else:
            # Generic fallback if we couldn't load config.
            console.print()
            console.print(
                "[yellow]⚠[/yellow]  Graph and semantic index are empty. "
                "Run [bold]codevira index --full[/bold] or [bold]codevira configure[/bold] to diagnose."
            )

    # v2.2.0: removed "reinstall to enable semantic search" tip — there
    # is no version of codevira 2.2+ that has semantic code search. The
    # tip pointed users at a non-existent capability and confused
    # first-contact users.

    if check_stale and stale_files:
        console.print("\n[yellow]Files requiring re-indexing:[/yellow]")
        for fp, _ in stale_files[:10]:
            console.print(f"  - {fp}")
        if len(stale_files) > 10:
            console.print(f"  ... and {len(stale_files) - 10} more.")

    db.close()

    if show_global:
        _print_global_status(console, Table, Panel)


def _print_global_status(console, Table, Panel):
    """Print cross-project inventory + launchd service status.

    P0-3 + P2-9 (rc.5): "Projects Tracked" reads from the canonical
    inventory helper so the number agrees with `codevira projects`
    and `codevira clean --dry-run`. Ghost / orphan numbers shown
    alongside so the user has the full picture.

    v3.0.0 (2026-05-22 surface-cut audit): the "Global Preferences"
    and "Global Rules" rows were removed. The audit deleted the
    preferences + learned_rules surface; those counts were always
    zero, taking up a row each for no signal.
    """
    try:
        from mcp_server._project_inventory import enumerate_projects, summarize

        inventory = summarize(enumerate_projects())
        error: str | None = None
    except Exception as e:
        inventory = {"tracked": 0, "ghost": 0, "orphan": 0, "stale": 0, "total": 0}
        error = str(e)

    g_table = Table(show_header=False, box=None)
    if error is not None:
        g_table.add_row("[cyan]Project Inventory:[/cyan]", f"[dim]error: {error}[/dim]")
    else:
        proj_summary = (
            f"{inventory['tracked']} tracked"
            + (
                f" · [yellow]{inventory['ghost']} ghost[/yellow]"
                if inventory["ghost"]
                else ""
            )
            + (
                f" · [red]{inventory['orphan']} orphan[/red]"
                if inventory["orphan"]
                else ""
            )
        )
        g_table.add_row("[cyan]Projects Tracked:[/cyan]", proj_summary)

    # Launchd service status (macOS only)
    try:
        from mcp_server.launchd import launchd_status

        ls = launchd_status()
        if ls.get("platform") == "not_macos":
            g_table.add_row("[cyan]Launchd Service:[/cyan]", "[dim]macOS only[/dim]")
        elif not ls.get("installed"):
            g_table.add_row("[cyan]Launchd Service:[/cyan]", "[dim]not installed[/dim]")
        elif ls.get("running"):
            g_table.add_row("[cyan]Launchd Service:[/cyan]", "[green]running[/green]")
        else:
            g_table.add_row(
                "[cyan]Launchd Service:[/cyan]",
                "[yellow]installed (not running)[/yellow]",
            )
    except Exception:
        pass

    console.print(
        Panel(
            g_table,
            title="[bold blue]Global Status[/bold blue]",
            expand=False,
            border_style="blue",
        )
    )


def cmd_generate_graph():
    from indexer.graph_generator import generate_graph_sqlite

    db_path = str(_cache_dir() / "graph" / "graph.db")
    print(f"Generating context graph nodes from {_project_root()} into SQLite")
    result = generate_graph_sqlite(str(_project_root()), db_path)

    print(f"  Files scanned: {result['files_processed']}")
    print(f"  Nodes added:   {result['nodes_added']}")
    print(f"  Nodes skipped: {result['nodes_skipped']}")


def cmd_bootstrap_roadmap():
    from indexer.graph_generator import generate_roadmap_stub

    from mcp_server.storage.paths import roadmap_path

    # The roadmap lives in the project (it moves with the folder), not the
    # data dir, which a centralized project keys by absolute path.
    roadmap_file = roadmap_path()
    if roadmap_file.exists():
        print(f"Roadmap already exists at {roadmap_file}")
        return
    generate_roadmap_stub(str(_project_root()), str(roadmap_file))


if __name__ == "__main__":
    from mcp_server._console import ensure_utf8_streams

    ensure_utf8_streams()
    parser = argparse.ArgumentParser(
        description="Codevira Codebase Indexer (SQLite + ChromaDB + SHA256)"
    )
    parser.add_argument(
        "--full", action="store_true", help="Perform a full rebuild of the index."
    )
    parser.add_argument(
        "--status", action="store_true", help="Show index status and outdated files."
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Watch for file changes and update incrementally.",
    )
    parser.add_argument(
        "--generate-graph",
        action="store_true",
        help="Auto-generate SQLite graph stubs.",
    )
    parser.add_argument(
        "--bootstrap-roadmap",
        action="store_true",
        help="Create initial roadmap.yaml stub.",
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress non-error output."
    )
    args = parser.parse_args()

    # v1.8.1 round-4 hardening: refuse $HOME / system root for the
    # `python -m indexer.index_codebase ...` direct entry. This bypasses
    # the `codevira index` CLI guard, so we add a parallel guard here.
    # `--status` is exempt — it's read-only and bails early on missing
    # graph.db without creating any state.
    if not args.status:
        from mcp_server.paths import get_project_root, is_invalid_project_root

        _rejection = is_invalid_project_root(get_project_root())
        if _rejection:
            print(f"Error: {_rejection}", file=sys.stderr)
            sys.exit(1)

    if args.status:
        cmd_status()
    elif args.full:
        cmd_full_rebuild()
        if args.generate_graph:
            print()
            cmd_generate_graph()
        if args.bootstrap_roadmap:
            print()
            cmd_bootstrap_roadmap()
    elif args.watch:
        cmd_watch()
    elif args.generate_graph:
        cmd_generate_graph()
        if args.bootstrap_roadmap:
            print()
            cmd_bootstrap_roadmap()
    elif args.bootstrap_roadmap:
        cmd_bootstrap_roadmap()
    else:
        cmd_incremental(quiet=args.quiet)
