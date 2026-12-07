"""Canonical project inventory — P0-2/P0-3/P0-4/P2-9 (rc.5, 2026-05-13 audit).

Pre-fix, ``status --global``, ``projects``, and ``clean --dry-run`` each
counted a different thing — and the JSON output of ``projects`` reported
``in_global_db: false`` for projects that WERE registered (the lookup was
keyed on a metadata.json field that ghost dirs don't have).

This module is the single source of truth for "what projects does codevira
know about on this machine?". Every CLI surface that talks about project
counts/listings reads from :func:`enumerate_projects`.

Definitions
-----------
* **tracked**  — has a row in ``global.db.projects`` whose ``path`` (or, as a
  fallback, ``git_remote``) matches a directory that's still a valid project
  root on disk. The canonical "I'm using codevira here" state.
* **ghost**    — has a directory under ``~/.codevira/projects/`` but is
  missing ``config.yaml`` and/or ``metadata.json``. Created as a side effect
  of an MCP tool call that touched ``get_data_dir()`` (Bug 21 family).
* **orphan**   — has a row in ``global.db.projects`` whose ``path`` is no
  longer a valid project root (deleted, moved, or v1.8.0-era $HOME bootstrap).
* **stale**    — has a directory under ``~/.codevira/projects/`` with
  nothing recognisable in it (no graph, no codeindex, no metadata).

A row can carry multiple flags simultaneously (e.g. tracked + has-data-dir).
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from mcp_server.storage.atomic import read_text_tolerant

#: The ONLY files a project data dir may hold and still count as pure cache.
#: Each is rebuilt from the repo (``codevira index`` / the next git scan);
#: nothing here is memory. Anything NOT listed is treated as memory and kept.
REBUILDABLE_FILE_NAMES = frozenset(
    {
        "graph.db",  # code graph
        "fixes.db",  # git fix history (rescanned from git log)
        "hash-cache.db",  # file-hash change detection
        "index.lock",  # reindex lock file (no content)
        ".DS_Store",  # Finder litter
    }
)
#: SQLite side files of a database in :data:`REBUILDABLE_FILE_NAMES`.
_SQLITE_SIDE_SUFFIXES = ("-wal", "-shm", "-journal")
#: Directory whose whole subtree is a rebuildable vector index.
_CODEINDEX_DIRNAME = "codeindex"


def is_rebuildable_cache_file(relative: Path) -> bool:
    """True when ``relative`` (path inside a project data dir) is a pure cache file."""
    if _CODEINDEX_DIRNAME in relative.parts[:-1]:
        return True
    name = relative.name
    for suffix in _SQLITE_SIDE_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name in REBUILDABLE_FILE_NAMES


def registry_path_problem(raw: str) -> str | None:
    """Why a registered path can never be a project, or None.

    Shared by doctor's registry check and the automatic registry cleanup so the
    two can never disagree. Two kinds:

      1. A path inside codevira's OWN home: a data directory registered as
         though it were a project (an old registration bug).
      2. An existing path refused by ``is_invalid_project_root`` ($HOME, a
         system directory).

    A path that is simply gone returns None: that is a ghost/orphan, handled
    by the rules that know whether memory still belongs to it.
    """
    from mcp_server.paths import get_global_home, is_invalid_project_root

    try:
        home = Path(get_global_home()).resolve()
        path = Path(raw).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path == home or home in path.parents:
        return "a codevira data directory, not a project"
    if not path.is_dir():
        return None
    reason = is_invalid_project_root(path)
    return reason.rstrip(".") if reason else None


def non_cache_entries(directory: Path) -> list[str]:
    """Everything under ``directory`` that is NOT a pure cache file.

    Empty list means the directory holds only rebuildable cache (or nothing).
    A symlink, or any file the allow-list does not name, is reported, so
    anything unexpected is kept rather than deleted. Unreadable -> reported
    as ``"<unreadable>"`` (keep).
    """
    found: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
            here = Path(dirpath)
            for d in dirnames:
                if (here / d).is_symlink():
                    found.append(str((here / d).relative_to(directory)))
            for f in filenames:
                full = here / f
                rel = full.relative_to(directory)
                if full.is_symlink() or not is_rebuildable_cache_file(rel):
                    found.append(str(rel))
    except OSError:
        found.append("<unreadable>")
    return sorted(found)


def is_cache_only(directory: Path) -> bool:
    """True when ``directory`` holds nothing but rebuildable cache."""
    return not non_cache_entries(directory)


@dataclass(frozen=True)
class ProjectEntry:
    """One row of the unified inventory."""

    # Identity
    slug: str | None  # ~/.codevira/projects/<slug> if present, else None
    canonical_path: str | None  # original_path from metadata.json OR projects.path
    name: str | None
    git_remote: str | None
    last_synced_at: str | None  # ISO timestamp from global.db, if registered

    # Disk presence
    has_data_dir: bool  # ~/.codevira/projects/<slug>/ exists
    has_config: bool
    has_metadata: bool
    has_graph: bool  # graph/graph.db file present
    has_codeindex: bool  # codeindex/ has at least one file
    has_roadmap: bool  # roadmap.yaml present (Bug 21 side-effect signal)
    size_bytes: int

    # Registration presence
    in_global_db: bool

    # Validity of canonical_path right now
    canonical_path_valid: bool  # exists + not a refused root

    # Added with the worktree registry: a data dir holding only rebuildable
    # cache; a registry path that is a LINKED git worktree (never a project);
    # and how many per-worktree caches sit under this project's ``worktrees/``.
    cache_only: bool = False
    linked_worktree: bool = False
    worktree_caches: int = 0

    @property
    def status(self) -> str:
        """Single-word classification used by all CLI surfaces.

        Precedence:
          1. tracked — in global.db AND canonical_path is currently valid
          2. orphan  — in global.db BUT canonical_path is invalid (deleted / refused root)
          3. ghost   — on disk WITH some real state (graph / codeindex / metadata / config)
                       but bookkeeping is incomplete
          4. stale   — directory exists but is essentially empty (nothing recognisable)
        """
        if self.linked_worktree and (self.cache_only or not self.has_data_dir):
            return "stale"  # a worktree is not a project; hidden, auto-pruned
        if self.in_global_db and self.canonical_path_valid:
            return "tracked"
        if self.in_global_db and not self.canonical_path_valid:
            return "orphan"
        # A dir of nothing but rebuildable cache is litter, whatever it holds.
        if self.cache_only:
            return "stale"
        # No-registration cases — disambiguate by how much real state is on disk.
        has_real_state = (
            self.has_graph
            or self.has_codeindex
            or self.has_config
            or self.has_metadata
            or self.has_roadmap
        )
        if self.has_data_dir and has_real_state:
            return "ghost"
        return "stale"


def enumerate_projects() -> list[ProjectEntry]:
    """Enumerate every project codevira knows about.

    Walks both ``~/.codevira/projects/`` (disk) and ``global.db.projects``
    (registration) and returns one entry per logical project. Logical
    identity is established by joining on:

    1. ``metadata.json::original_path`` ↔ ``projects.path`` (preferred).
    2. ``metadata.json::git_remote``    ↔ ``projects.git_remote`` (fallback —
       fixes P0-4 false negatives where a ghost dir lacks metadata.json
       but the project IS registered under its canonical path).

    Always safe — never raises; missing files / corrupt DBs degrade to empty.
    """
    from mcp_server.paths import (
        _sanitize_path_key,
        get_global_db_path,
        get_global_home,
        is_invalid_project_root,
    )

    home = get_global_home()
    projects_dir = home / "projects"
    db_path = get_global_db_path()

    # ---- Load registered rows ----------------------------------------
    registered_by_path: dict[str, dict] = {}
    registered_by_remote: dict[str, dict] = {}
    registered_by_slug: dict[str, dict] = {}
    if db_path.is_file():
        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            for r in conn.execute(
                "SELECT path, name, language, git_remote, last_synced_at FROM projects"
            ).fetchall():
                row = dict(r)
                registered_by_path[row["path"]] = row
                rem = row.get("git_remote")
                if rem:
                    registered_by_remote[rem] = row
                # Slug fallback (2026-08): a data dir written by a code path
                # that only touched graph/fixes.db (fix-history scan) has no
                # metadata.json / git_remote to join on — but its directory
                # NAME is _sanitize_path_key(project_path). Matching on that
                # lets such a dir resolve to its registration (tracked)
                # instead of splitting into a phantom tracked row + a false
                # 'stale' leftover. See D00013I follow-up.
                try:
                    registered_by_slug[_sanitize_path_key(row["path"])] = row
                except Exception:
                    # best-effort; a bad path just misses the slug fallback
                    pass
            conn.close()
        except sqlite3.DatabaseError:
            pass

    # ---- Walk disk -----------------------------------------------------
    matched_db_paths: set[str] = set()
    entries: list[ProjectEntry] = []

    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir()):
            if not child.is_dir():
                continue
            entry = _inspect_disk(
                child, registered_by_path, registered_by_remote, registered_by_slug
            )
            entries.append(entry)
            if entry.in_global_db and entry.canonical_path:
                matched_db_paths.add(entry.canonical_path)

    # ---- Add registered-but-no-disk-dir rows (the AgentStore case
    #      from the audit: in global.db, no local data dir) ---------
    for path, row in registered_by_path.items():
        if path in matched_db_paths:
            continue
        # Was this row matched via git_remote already?
        if any(e.canonical_path == path for e in entries if e.canonical_path):
            continue
        try:
            valid = Path(path).is_dir() and is_invalid_project_root(Path(path)) is None
        except Exception:
            valid = False
        entries.append(
            ProjectEntry(
                slug=None,
                canonical_path=path,
                name=row.get("name"),
                git_remote=row.get("git_remote"),
                last_synced_at=row.get("last_synced_at"),
                has_data_dir=False,
                has_config=False,
                has_metadata=False,
                has_graph=False,
                has_codeindex=False,
                has_roadmap=False,
                size_bytes=0,
                in_global_db=True,
                canonical_path_valid=valid,
                linked_worktree=_is_linked(path),
            )
        )

    return entries


def _inspect_disk(
    slug_dir: Path,
    by_path: dict[str, dict],
    by_remote: dict[str, dict],
    by_slug: dict[str, dict] | None = None,
) -> ProjectEntry:
    """Build a ProjectEntry from a ~/.codevira/projects/<slug> directory."""
    from mcp_server.paths import is_invalid_project_root

    metadata_path = slug_dir / "metadata.json"
    config_path = slug_dir / "config.yaml"
    graph_db = slug_dir / "graph" / "graph.db"
    codeindex_dir = slug_dir / "codeindex"

    has_metadata = metadata_path.is_file()
    has_config = config_path.is_file()
    has_graph = graph_db.is_file()
    has_codeindex = codeindex_dir.is_dir() and any(codeindex_dir.iterdir())
    # The live roadmap is in the project now; what a slug dir can still hold is
    # a pre-4.3.0 one, or the copy kept after it was moved into the project.
    # Both are real state, so neither makes the dir look like empty litter.
    has_roadmap = (slug_dir / "roadmap.yaml").is_file() or (
        slug_dir / "roadmap.yaml.moved-into-project"
    ).is_file()

    canonical_path: str | None = None
    git_remote: str | None = None
    if has_metadata:
        try:
            meta = json.loads(read_text_tolerant(metadata_path))
            canonical_path = meta.get("original_path")
            git_remote = meta.get("git_remote")
        except Exception:
            pass

    # Two-step registration lookup (P0-4 fix): try canonical_path first,
    # then fall back to git_remote — so ghost dirs without metadata can
    # still match if they share a git_remote with a registered row.
    db_row: dict | None = None
    if canonical_path and canonical_path in by_path:
        db_row = by_path[canonical_path]
    elif git_remote and git_remote in by_remote:
        db_row = by_remote[git_remote]
        canonical_path = db_row["path"]
    elif by_slug and slug_dir.name in by_slug:
        # Third fallback: a metadata-less dir (e.g. only graph/fixes.db from
        # a fix-history scan) whose NAME is _sanitize_path_key(project_path).
        # Recover its registration from the slug so it resolves to tracked
        # (or orphan, if the root is gone) instead of a false 'stale'
        # leftover — and so it doesn't also appear as a phantom db-only row.
        db_row = by_slug[slug_dir.name]
        canonical_path = db_row["path"]
        git_remote = db_row.get("git_remote")
    in_global_db = db_row is not None

    name = (db_row or {}).get("name")
    last_synced_at = (db_row or {}).get("last_synced_at")

    canonical_path_valid = False
    if canonical_path:
        try:
            p = Path(canonical_path)
            canonical_path_valid = p.is_dir() and is_invalid_project_root(p) is None
        except Exception:
            canonical_path_valid = False

    return ProjectEntry(
        slug=slug_dir.name,
        canonical_path=canonical_path,
        name=name,
        git_remote=git_remote,
        last_synced_at=last_synced_at,
        has_data_dir=True,
        has_config=has_config,
        has_metadata=has_metadata,
        has_graph=has_graph,
        has_codeindex=has_codeindex,
        has_roadmap=has_roadmap,
        size_bytes=_dir_size(slug_dir),
        in_global_db=in_global_db,
        canonical_path_valid=canonical_path_valid,
        cache_only=is_cache_only(slug_dir),
        linked_worktree=bool(canonical_path) and _is_linked(canonical_path),
        worktree_caches=_count_worktree_caches(slug_dir),
    )


def _is_linked(path: str | None) -> bool:
    """True when ``path`` is a linked git worktree. Never raises."""
    if not path:
        return False
    try:
        from mcp_server.paths import is_linked_worktree

        return is_linked_worktree(path)
    except Exception:  # noqa: BLE001
        return False


def _count_worktree_caches(slug_dir: Path) -> int:
    """How many per-worktree cache dirs this project holds."""
    try:
        from mcp_server.paths import WORKTREE_CACHES_DIRNAME

        root = slug_dir / WORKTREE_CACHES_DIRNAME
        return sum(1 for c in root.iterdir() if c.is_dir()) if root.is_dir() else 0
    except OSError:
        return 0


def _dir_size(p: Path) -> int:
    total = 0
    try:
        for child in p.rglob("*"):
            if child.is_file():
                try:
                    total += child.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def summarize(entries: list[ProjectEntry]) -> dict:
    """Compute the canonical summary numbers used everywhere.

    Returns a dict with keys:
      tracked, ghost, orphan, stale, total
    All four are non-overlapping (one entry → one status).
    """
    counts = {"tracked": 0, "ghost": 0, "orphan": 0, "stale": 0}
    for e in entries:
        counts[e.status] = counts.get(e.status, 0) + 1
    counts["total"] = sum(counts.values())
    return counts


# ``codevira prune`` (ghost mode) sweeps a *stale* dir when it holds only
# rebuildable cache (any size), or when it is this small. A bigger stale dir
# that holds something else has real bytes on disk that prune will NOT silently
# delete.
EMPTY_STALE_MAX_BYTES = 10 * 1024


def empty_stale_dirs(entries: list[ProjectEntry]) -> list[ProjectEntry]:
    """Stale dirs that ``codevira prune`` will actually remove.

    The single source of truth for "which stale leftovers are removable",
    shared by ``prune`` (``_cmd_clean_ghosts``) and doctor's
    ``ghost_projects`` check. prune treats a stale dir as a removable "empty
    leftover" only when it has a slug, a data dir on disk, and is under
    :data:`EMPTY_STALE_MAX_BYTES`.

    Doctor derives its stale-leftover count from this same helper so the two
    can never disagree. Pre-fix (v4.0.0) doctor counted *every* stale dir —
    including multi-KB fix-history shells prune skips — and told the user to
    run a command (``codevira clean``) that removed none of them and, worse,
    was the deprecated full uninstaller.
    """
    out: list[ProjectEntry] = []
    for e in entries:
        if e.status != "stale" or not e.slug or not e.has_data_dir:
            continue
        # A dir of nothing but rebuildable cache is removable at ANY size:
        # nothing in it is memory (see REBUILDABLE_FILE_NAMES).
        if e.cache_only:
            out.append(e)
            continue
        try:
            if e.size_bytes > EMPTY_STALE_MAX_BYTES:
                continue
        except (TypeError, ValueError):
            # Unknown/garbage size → be conservative, don't offer to remove it.
            continue
        out.append(e)
    return out
