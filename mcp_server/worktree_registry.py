"""Keep ``~/.codevira`` free of git-worktree litter, automatically.

A linked git worktree is a second checkout of one project, never a project of
its own (see :func:`mcp_server.paths.linked_worktree_main`). Three jobs live here:

1. :func:`gc_worktree_caches` -- delete the per-worktree caches under
   ``<main-key>/worktrees/`` whose worktree is gone (or untouched for a month).
   Throttled to once a day per project; runs off the request path.
2. :func:`run_registry_cleanup` -- the one-time (idempotent, throttled)
   cleanup of what older versions left behind: top-level project dirs that
   hold only rebuildable cache, and ``global.db`` rows for worktrees or for
   paths that no longer exist and have no memory.
3. :func:`start_background_gc` -- the entry point the server and the daemon
   call at startup.

Safety rules (each one has a test):

* Memory is never deleted. A directory is removed only if EVERY file in it is
  on the explicit allow-list in :mod:`mcp_server._project_inventory`; one
  unknown file keeps the whole directory, and it is reported.
* GC deletes only inside ``<main-key>/worktrees/`` (:func:`_remove_cache_dir`
  re-checks this on every removal, symlinks included).
* A worktree that is ``locked`` in git, and the worktree in use, are never
  collected. If git cannot be asked, nothing is collected.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from mcp_server.storage.atomic import read_text_tolerant

logger = logging.getLogger(__name__)

TTL_ENV = "CODEVIRA_WORKTREE_CACHE_TTL_DAYS"
DEFAULT_TTL_DAYS = 30.0
#: Minimum gap between two runs of either job, per project / per machine.
THROTTLE_SECONDS = 24 * 60 * 60
GC_STAMP_NAME = ".gc-stamp"
CLEANUP_STAMP_NAME = ".registry-cleanup-stamp"
#: Escape hatch for both automatic jobs.
DISABLE_ENV = "CODEVIRA_NO_WORKTREE_GC"
_GIT_TIMEOUT_S = 15


def _ttl_seconds() -> float:
    try:
        days = float(os.environ.get(TTL_ENV, DEFAULT_TTL_DAYS))
    except ValueError:
        days = DEFAULT_TTL_DAYS
    return max(days, 0.0) * 86400


def _disabled() -> bool:
    return os.environ.get(DISABLE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _throttled(stamp: Path, now: float) -> bool:
    try:
        return (now - stamp.stat().st_mtime) < THROTTLE_SECONDS
    except OSError:
        return False


def _touch(stamp: Path) -> None:
    try:
        stamp.touch()
    except OSError:
        pass


# --------------------------------------------------------------------------
# git worktree list
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ListedWorktree:
    path: str
    locked: bool


def list_worktrees(main_root: Path) -> list[ListedWorktree] | None:
    """``git worktree list --porcelain`` of ``main_root``; ``None`` if git can't say."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(main_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out: list[ListedWorktree] = []
    path: str | None = None
    locked = False
    for line in proc.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            path, locked = line[len("worktree ") :], False
        elif line.startswith("locked"):
            locked = True
        elif not line.strip() and path is not None:
            out.append(ListedWorktree(path, locked))
            path, locked = None, False
    return out or None


# --------------------------------------------------------------------------
# GC of per-worktree caches
# --------------------------------------------------------------------------


def _newest_mtime(directory: Path) -> float:
    newest = 0.0
    for dirpath, _dirs, files in os.walk(directory, followlinks=False):
        for f in files:
            try:
                newest = max(newest, (Path(dirpath) / f).lstat().st_mtime)
            except OSError:
                continue
    if newest == 0.0:
        try:
            newest = directory.lstat().st_mtime
        except OSError:
            pass
    return newest


def _remove_cache_dir(caches_root: Path, target: Path) -> bool:
    """Delete ``target`` iff it is a real (non-symlink) directory DIRECTLY
    inside ``caches_root``. The only deletion GC performs.

    Returns False, deleting nothing, for anything else -- a symlink, a path
    that resolves elsewhere, ``caches_root`` itself.
    """
    try:
        if target.is_symlink() or not target.is_dir():
            return False
        real_root = Path(os.path.realpath(caches_root))
        real_target = Path(os.path.realpath(target))
        if real_target.parent != real_root or real_target == real_root:
            return False
        if real_root.name != "worktrees":
            return False
        shutil.rmtree(real_target)
        return True
    except OSError as exc:
        logger.warning("worktree cache GC: could not remove %s: %s", target, exc)
        return False


def gc_worktree_caches(
    main_root: Path,
    *,
    current_worktree: Path | None = None,
    now: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Remove dead or expired per-worktree caches of ``main_root``'s project.

    A cache dir ``worktrees/<key>`` is removed when its worktree is not in
    ``git worktree list`` of the main checkout, or when its newest file is
    older than ``CODEVIRA_WORKTREE_CACHE_TTL_DAYS`` (30). Never removed: a
    worktree git reports as ``locked``, ``current_worktree``, and any dir that
    holds a file outside the rebuildable allow-list. If git cannot be asked,
    nothing is removed.

    Throttled to once per 24 h per project through ``worktrees/.gc-stamp``
    (``force=True`` bypasses). Creates nothing when there are no caches.
    """
    from mcp_server._project_inventory import is_cache_only
    from mcp_server.paths import _sanitize_path_key, worktree_caches_root

    result: dict[str, Any] = {"ran": False, "removed": [], "kept": 0, "reason": ""}
    main_root = Path(main_root)
    caches_root = worktree_caches_root(main_root)
    if not caches_root.is_dir():
        result["reason"] = "no worktree caches"
        return result
    now = time.time() if now is None else now
    stamp = caches_root / GC_STAMP_NAME
    if not force and _throttled(stamp, now):
        result["reason"] = "throttled"
        return result

    listed = list_worktrees(main_root)
    if listed is None:
        result["reason"] = "git worktree list unavailable"
        return result  # no stamp: retry at the next start

    live = {_sanitize_path_key(w.path) for w in listed}
    locked = {_sanitize_path_key(w.path) for w in listed if w.locked}
    protected = set(locked)
    if current_worktree is not None:
        protected.add(_sanitize_path_key(current_worktree))
    ttl = _ttl_seconds()

    result["ran"] = True
    kept = 0
    try:
        children = sorted(c for c in caches_root.iterdir() if c.is_dir())
    except OSError:
        children = []
    for child in children:
        key = child.name
        if key in protected:
            kept += 1
            continue
        dead = key not in live
        expired = (now - _newest_mtime(child)) > ttl
        if not (dead or expired):
            kept += 1
            continue
        if not is_cache_only(child):
            kept += 1  # something unexpected in there: never delete it
            continue
        if _remove_cache_dir(caches_root, child):
            result["removed"].append(
                {"key": key, "reason": "worktree gone" if dead else "expired"}
            )
        else:
            kept += 1
    result["kept"] = kept
    _touch(stamp)
    if result["removed"]:
        logger.info(
            "Removed %d stale worktree cache(s) of %s",
            len(result["removed"]),
            main_root,
        )
    return result


def start_background_gc(project_root: Path | None = None) -> threading.Thread | None:
    """Run GC for ``project_root``'s project on a daemon thread. Never raises.

    Called at server startup and when the daemon first binds a project. The
    thread does no work (and creates nothing) unless caches exist.
    """
    if _disabled():
        return None
    try:
        from mcp_server.paths import (
            get_project_root,
            is_invalid_project_root,
            project_identity_root,
            with_current_project,
            worktree_caches_root,
        )

        root = Path(project_root) if project_root is not None else get_project_root()
        if is_invalid_project_root(root) is not None:
            return None
        main = project_identity_root(root)
        if not worktree_caches_root(main).is_dir():
            return None  # nothing to collect: no thread, nothing created
    except Exception as exc:  # noqa: BLE001
        logger.debug("worktree GC not started: %s", exc)
        return None

    def _run() -> None:
        try:
            gc_worktree_caches(main, current_worktree=root)
        except Exception as exc:  # noqa: BLE001 -- housekeeping must never crash a server
            logger.warning("worktree cache GC failed: %s", exc)

    thread = threading.Thread(
        target=with_current_project(_run), name="codevira-worktree-gc", daemon=True
    )
    thread.start()
    return thread


# --------------------------------------------------------------------------
# One-time (throttled, idempotent) cleanup of the registry
# --------------------------------------------------------------------------


@dataclass
class CleanupPlan:
    """What :func:`run_registry_cleanup` would do. Computed without writing."""

    remove_dirs: list[dict[str, Any]] = field(default_factory=list)
    keep_dirs: list[dict[str, Any]] = field(default_factory=list)
    remove_rows: list[dict[str, Any]] = field(default_factory=list)
    keep_rows: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "remove_dirs": self.remove_dirs,
            "keep_dirs": self.keep_dirs,
            "remove_rows": self.remove_rows,
            "keep_rows": self.keep_rows,
        }


def _dir_bytes(p: Path) -> int:
    total = 0
    for dirpath, _d, files in os.walk(p, followlinks=False):
        for f in files:
            try:
                total += (Path(dirpath) / f).lstat().st_size
            except OSError:
                pass
    return total


def _read_rows(db_path: Path) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
        if "path" not in cols:
            return []
        sel = ", ".join(
            c for c in ("path", "name", "language", "git_remote") if c in cols
        )
        return [dict(r) for r in conn.execute(f"SELECT {sel} FROM projects")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _path_exists(path: str) -> bool:
    try:
        return Path(path).is_dir()
    except (OSError, ValueError):
        return False


def plan_registry_cleanup(protect_slugs: set[str] | None = None) -> CleanupPlan:
    """Decide what to delete, touching nothing.

    * Directory under ``~/.codevira/projects/`` -> removed iff it is NOT the data
      dir of a tracked project (nor in ``protect_slugs``) AND every file in it is
      rebuildable cache. Otherwise kept, with the reason.
    * ``global.db`` row -> removed iff its path is a linked worktree, or its path
      no longer exists AND no data dir holding memory belongs to it. Otherwise kept.
    """
    from mcp_server._project_inventory import enumerate_projects, non_cache_entries
    from mcp_server.paths import (
        _sanitize_path_key,
        get_global_db_path,
        get_global_home,
        is_linked_worktree,
    )

    plan = CleanupPlan()
    protect = set(protect_slugs or ())
    projects_dir = get_global_home() / "projects"
    rows = _read_rows(get_global_db_path())
    worktree_paths = {r["path"] for r in rows if is_linked_worktree(r["path"])}

    tracked = {
        e.slug
        for e in enumerate_projects()
        if e.status == "tracked"
        and e.slug
        and e.canonical_path not in worktree_paths
        and not e.linked_worktree
    }

    memory_dirs: dict[str, list[str]] = {}  # slug -> memory files
    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir()):
            if not child.is_dir() or child.is_symlink():
                continue
            slug = child.name
            extra = non_cache_entries(child)
            if extra:
                memory_dirs[slug] = extra
            info = {"slug": slug, "bytes": _dir_bytes(child)}
            if slug in tracked:
                plan.keep_dirs.append({**info, "why": "data dir of a tracked project"})
            elif slug in protect:
                plan.keep_dirs.append(
                    {**info, "why": "data dir of the running project"}
                )
            elif extra:
                plan.keep_dirs.append(
                    {**info, "why": "holds memory", "files": extra[:8]}
                )
            else:
                plan.remove_dirs.append({**info, "why": "rebuildable cache only"})

    # A dir also "belongs" to a row through metadata.json::original_path.
    meta_owner: dict[str, str] = {}
    for slug in memory_dirs:
        try:
            meta = json.loads(read_text_tolerant(projects_dir / slug / "metadata.json"))
            if meta.get("original_path"):
                meta_owner[str(meta["original_path"])] = slug
        except (OSError, ValueError):
            pass

    for row in rows:
        path = row["path"]
        slug_by_key = _sanitize_path_key(path)
        holder = slug_by_key if slug_by_key in memory_dirs else meta_owner.get(path)
        if path in worktree_paths:
            plan.remove_rows.append({**row, "why": "linked git worktree"})
        elif _invalid_root(path):
            # e.g. a row naming codevira's OWN data dir (an old registration
            # bug). Only the row goes; no directory is touched by this rule.
            plan.remove_rows.append(
                {**row, "why": f"cannot be a project: {_invalid_root(path)}"}
            )
        elif not _path_exists(path):
            if holder:
                plan.keep_rows.append(
                    {**row, "why": f"path gone but {holder} holds memory"}
                )
            else:
                plan.remove_rows.append(
                    {**row, "why": "path no longer exists, no memory"}
                )
        else:
            plan.keep_rows.append({**row, "why": "existing project"})
    return plan


def _invalid_root(path: str) -> str | None:
    """Why ``path`` can never be a project (the rule doctor reports), or None."""
    from mcp_server._project_inventory import registry_path_problem

    return registry_path_problem(path)


def _write_manifest(plan: CleanupPlan, removed: dict[str, Any]) -> Path | None:
    from mcp_server.paths import get_global_home

    try:
        logs = get_global_home() / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = logs / f"prune-{ts}.json"
        body = {
            "ts": ts,
            "what": "worktree registry cleanup: cache-only project dirs and "
            "global.db rows of worktrees / vanished paths",
            "removed": removed,
            "kept_dirs": plan.keep_dirs,
            "kept_rows_count": len(plan.keep_rows),
        }
        path.write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
        return path
    except OSError as exc:
        logger.warning("could not write cleanup manifest: %s", exc)
        return None


def run_registry_cleanup(
    *,
    dry_run: bool = False,
    force: bool = False,
    protect_slugs: set[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Execute :func:`plan_registry_cleanup` and write a manifest.

    Throttled to once a day per machine (stamp ``~/.codevira/.registry-cleanup-stamp``)
    and idempotent: a second run finds nothing to do. Never raises.
    """
    from mcp_server.paths import get_global_db_path, get_global_home

    result: dict[str, Any] = {"ran": False}
    if _disabled():
        result["reason"] = "disabled"
        return result
    try:
        home = get_global_home()
        stamp = home / CLEANUP_STAMP_NAME
        now = time.time() if now is None else now
        if not dry_run and not force and _throttled(stamp, now):
            result["reason"] = "throttled"
            return result
        plan = plan_registry_cleanup(protect_slugs)
        result["plan"] = plan.to_dict()
        if dry_run:
            return result
        # Claim the slot first so concurrent server starts don't all re-plan.
        _touch(stamp)

        removed: dict[str, Any] = {"dirs": [], "rows": []}
        projects_dir = home / "projects"
        for d in plan.remove_dirs:
            target = projects_dir / d["slug"]
            try:
                if (
                    target.is_symlink()
                    or not target.is_dir()
                    or target.parent.resolve() != projects_dir.resolve()
                ):
                    continue
                # Re-check at the moment of deletion: another process (a 4.2.0
                # server still running) may have written something real into
                # it since the plan was made.
                from mcp_server._project_inventory import non_cache_entries

                if non_cache_entries(target):
                    continue
                shutil.rmtree(target)
                removed["dirs"].append(d)
            except OSError as exc:
                logger.warning("registry cleanup: could not remove %s: %s", target, exc)
        if plan.remove_rows:
            removed["rows"] = _delete_rows(get_global_db_path(), plan.remove_rows)
        if removed["dirs"] or removed["rows"]:
            result["manifest"] = str(_write_manifest(plan, removed))
            logger.info(
                "Registry cleanup: removed %d cache-only dir(s), %d registry row(s)",
                len(removed["dirs"]),
                len(removed["rows"]),
            )
        result["ran"] = True
        result["removed"] = removed
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("registry cleanup skipped: %s", exc)
        result["error"] = str(exc)
        return result


def _delete_rows(db_path: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Delete the planned ``projects`` rows. Returns the rows actually removed."""
    removed: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(str(db_path), timeout=10)
    except sqlite3.Error:
        return removed
    try:
        for row in rows:
            cur = conn.execute("DELETE FROM projects WHERE path = ?", (row["path"],))
            if cur.rowcount > 0:
                removed.append(row)
        conn.commit()
    except sqlite3.Error as exc:
        logger.warning("registry cleanup: could not update global.db: %s", exc)
    finally:
        conn.close()
    return removed
