"""
migrate.py — Legacy → Centralized storage migration for Codevira v1.6.

Migrates per-project .codevira/ directories into ~/.codevira/projects/<key>/
so that data lives centrally and no longer pollutes the project tree.

Key behaviors:
- Idempotent: safe to call multiple times; second call is a no-op.
- Non-destructive: renames old .codevira/ to .codevira.migrated/ (not deleted).
- SQLite-safe: uses sqlite3.Connection.backup() to copy WAL-mode databases.
- Partial-migration recovery: if metadata.json is missing from centralized dir,
  migration is re-run from scratch.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def _codevira_version() -> str:
    try:
        from mcp_server import __version__

        return __version__
    except Exception:
        return "unknown"


def detect_migration_needed(project_root: Path) -> bool:
    """Return True if the project has a legacy .codevira/ that needs migration.

    Conditions:
      - <project_root>/.codevira/config.yaml exists (legacy initialized project)
      - No corresponding centralized dir with metadata.json exists yet
    """
    from mcp_server.paths import _sanitize_path_key, get_global_home

    legacy = project_root / ".codevira"
    if not (legacy / "config.yaml").is_file():
        return False

    key = _sanitize_path_key(project_root)
    centralized = get_global_home() / "projects" / key
    # Migration complete only if metadata.json is present
    if (centralized / "metadata.json").is_file():
        return False

    return True


def migrate_to_centralized(project_root: Path) -> dict:
    """Migrate <project_root>/.codevira/ to ~/.codevira/projects/<key>/.

    Returns a summary dict:
      {migrated: True, files_copied: N, old_path: str, new_path: str}
    or
      {migrated: False, reason: str}

    Migration steps:
      1. Create centralized directory structure
      2. Copy config.yaml and roadmap.yaml
      3. Copy graph.db via sqlite3 backup API (WAL-safe)
      4. Copy codeindex/ directory (ChromaDB persistent storage)
      5. Write metadata.json
      6. Update global.db project registry
      7. Rename old .codevira/ → .codevira.migrated/ (safety net)
    """
    from mcp_server.paths import (
        _sanitize_path_key,
        _get_git_remote_url,
        get_global_home,
        get_global_db_path,
    )

    legacy = project_root / ".codevira"
    if not (legacy / "config.yaml").is_file():
        return {"migrated": False, "reason": "No legacy .codevira/config.yaml found"}

    key = _sanitize_path_key(project_root)
    centralized = get_global_home() / "projects" / key

    # Already migrated?
    if (centralized / "metadata.json").is_file():
        return {"migrated": False, "reason": "Already migrated"}

    # v3.7.1: NEVER migrate a store that deliberately lives in the repo.
    #
    # Two cases, same conclusion — leave it alone:
    #   * git_shared: true  — the team model (`codevira init --shared`): memory
    #     is committed on purpose so teammates share the decision log.
    #   * the store is git-tracked — even without the flag, renaming it away
    #     shows up as a wall of deletions in the user's working tree, which
    #     reads exactly like data loss.
    # Migrating either case would break in-repo/team sharing and alarm the user.
    try:
        from mcp_server.cli_init import _read_git_shared

        if _read_git_shared(legacy / "config.yaml"):
            return {
                "migrated": False,
                "reason": "git_shared: in-repo store is intentional",
            }
    except Exception:  # noqa: BLE001 — never let this check block startup
        pass
    try:
        from mcp_server.paths import git_tracked_memory_files

        if git_tracked_memory_files(project_root):
            return {
                "migrated": False,
                "reason": "store is git-tracked; keeping it in-repo",
            }
    except Exception:  # noqa: BLE001
        pass

    logger.info("Migrating %s → %s", legacy, centralized)

    # Create directory structure
    (centralized / "graph").mkdir(parents=True, exist_ok=True)
    (centralized / "codeindex").mkdir(parents=True, exist_ok=True)
    (centralized / "logs").mkdir(parents=True, exist_ok=True)

    files_copied = 0

    # 1. Copy config.yaml
    src_config = legacy / "config.yaml"
    dst_config = centralized / "config.yaml"
    shutil.copy2(src_config, dst_config)
    files_copied += 1

    # 2. roadmap.yaml is deliberately NOT copied. It is memory, not a derived
    #    artifact: it lives in <project>/.codevira/ and moves with the folder.
    #    A centralized copy would be keyed by the absolute path, go stale the
    #    moment the in-repo file changes, and be stranded by a rename.

    # 2b. Copy EVERY remaining store file/dir (v3.7.1 fix).
    #
    # This step used to not exist, and it orphaned every project's memory: the
    # migration copied config/roadmap/graph/codeindex, then renamed the legacy
    # dir away — so decisions.jsonl, sessions.jsonl, outcomes.jsonl,
    # skills.jsonl, digest.jsonl and manifest.yaml never reached the
    # destination. The centralized store then read as ZERO decisions while the
    # real history sat unreachable in .codevira.migrated/.
    #
    # We deliberately copy by EXCLUSION rather than an allow-list: the original
    # bug happened because the JSONL memory files were added to the store after
    # this migration was written and nobody updated a hard-coded list. Anything
    # added in future is carried over automatically.
    _ALREADY_HANDLED_FILES = {"config.yaml", "roadmap.yaml", "metadata.json"}
    _ALREADY_HANDLED_DIRS = {"graph", "codeindex", "logs"}
    for entry in legacy.iterdir():
        if entry.name.endswith(".lock"):
            continue  # stale lock files must never travel
        if entry.is_file() and entry.name not in _ALREADY_HANDLED_FILES:
            shutil.copy2(entry, centralized / entry.name)
            files_copied += 1
        elif entry.is_dir() and entry.name not in _ALREADY_HANDLED_DIRS:
            dst_dir = centralized / entry.name
            if dst_dir.exists():
                shutil.rmtree(dst_dir)
            shutil.copytree(entry, dst_dir)
            files_copied += 1

    # 3. Copy graph.db via sqlite3 backup API (safe under WAL mode)
    src_db = legacy / "graph" / "graph.db"
    dst_db = centralized / "graph" / "graph.db"
    if src_db.exists():
        src_conn = None
        dst_conn = None
        try:
            src_conn = sqlite3.connect(str(src_db))
            dst_conn = sqlite3.connect(str(dst_db))
            src_conn.backup(dst_conn)
            files_copied += 1
        except Exception as e:
            logger.warning(
                "Could not backup graph.db via API, falling back to copy: %s", e
            )
            # Fallback: copy main db + WAL/SHM files if present
            shutil.copy2(src_db, dst_db)
            for suffix in ("-wal", "-shm"):
                wal_file = src_db.parent / (src_db.name + suffix)
                if wal_file.exists():
                    shutil.copy2(wal_file, dst_db.parent / (dst_db.name + suffix))
            files_copied += 1
        finally:
            if src_conn:
                src_conn.close()
            if dst_conn:
                dst_conn.close()

    # 4. Copy codeindex/ (ChromaDB directory)
    src_index = legacy / "codeindex"
    dst_index = centralized / "codeindex"
    if src_index.exists() and src_index.is_dir():
        if dst_index.exists():
            shutil.rmtree(dst_index)
        shutil.copytree(src_index, dst_index)
        files_copied += 1

    # 5. Write metadata.json
    git_remote = _get_git_remote_url(project_root)
    metadata = {
        "path_key": key,
        "git_remote": git_remote,
        "original_path": str(project_root),
        "migrated_at": datetime.now(timezone.utc).isoformat(),
        "version": _codevira_version(),
    }
    from mcp_server.storage.atomic import atomic_write_text

    atomic_write_text(centralized / "metadata.json", json.dumps(metadata, indent=2))

    # 6. Update global.db project registry
    gdb = None
    try:
        from indexer.global_db import GlobalDB

        gdb = GlobalDB(get_global_db_path())
        _ensure_git_remote_column(gdb)
        gdb.register_project(
            path=str(centralized),
            name=project_root.name,
            language="unknown",
            git_remote=git_remote,
        )
    except Exception as e:
        logger.warning("Could not update global.db during migration: %s", e)
    finally:
        if gdb is not None:
            gdb.close()

    # Invalidate the data-dir cache so get_data_dir() now returns the newly
    # populated centralized directory, not the old legacy path.
    try:
        from mcp_server.paths import invalidate_data_dir_cache

        invalidate_data_dir_cache(project_root)
    except Exception:
        pass  # Cache invalidation is best-effort; migration proceeds regardless

    # 7. KEEP the in-repo store in place. NON-DESTRUCTIVE by design (v3.7.1).
    #
    # This step used to rename the in-repo dir to `.codevira.migrated/`, and
    # that is what destroyed users' memory. The premise was wrong: the memory
    # layer NEVER reads the centralized directory.
    # `storage/paths.py::codevira_dir()` hardcodes `<project>/.codevira` and is
    # the sole route for decisions / sessions / outcomes / skills / digest /
    # manifest / roadmap / enforcement. `get_data_dir()` is consulted only for
    # graph.db, codeindex/, logs/ and config.yaml. So writing the JSONL files
    # centrally puts them where nothing will ever read them, and renaming the
    # source away made every decision invisible on the next start (reproduced
    # end-to-end: 5 decisions recorded, 0 readable afterwards).
    #
    # Centralization is a MIRROR of derived/global artifacts, never a move of
    # the source of truth. With no rename there is nothing to strand, and no
    # `.codevira.migrated/` for a later run — or `prune --legacy` — to delete.
    logger.info(
        "Centralized %d artifact(s) for %s → %s. The in-repo .codevira/ store "
        "stays in place: it is the source of truth for memory.",
        files_copied,
        project_root,
        centralized,
    )

    return {
        "migrated": True,
        "files_copied": files_copied,
        "old_path": str(legacy),
        "new_path": str(centralized),
        "legacy_kept": True,
    }


def cleanup_legacy_dir(project_root: Path) -> bool:
    """Remove the .codevira.migrated/ safety-net directory after confirmation.

    Returns True if the directory was removed, False if it didn't exist or was
    REFUSED because it still holds the only copy of the project's memory.

    v3.7.1 safety guard: for a project hit by the pre-3.7.1 migration bug this
    directory is the ONLY surviving copy of the decision log, so deleting it is
    unrecoverable. `codevira prune --legacy` describes these dirs as "harmless
    but accumulate over time" and rmtree'd them unconditionally. We now refuse
    unless every memory file it holds is already present in-repo.
    """
    backup = project_root / ".codevira.migrated"
    if not backup.exists():
        return False

    in_repo = project_root / ".codevira"
    # Same definition the recovery migration restores from, so the guard can
    # never protect less than recovery replaces (which silently deleted
    # checkpoints/, learned_weights.json and working_archived/) nor demand more
    # than it can restore (which wedged the guard shut permanently).
    unsafe = [
        e.name for e in belongs_in_repo(backup) if not (in_repo / e.name).exists()
    ]
    if unsafe:
        logger.warning(
            "REFUSING to delete %s — it still holds the only copy of: %s. "
            "Start codevira in this project (the recovery migration restores "
            "them in-repo), then retry.",
            backup,
            ", ".join(sorted(unsafe)),
        )
        return False

    shutil.rmtree(backup)
    logger.info("Removed legacy backup dir: %s", backup)
    return True


def _ensure_git_remote_column(gdb) -> None:
    """Add git_remote column to global_db.projects if not present (v1.6 schema upgrade)."""
    try:
        cols = [
            row[1] for row in gdb.conn.execute("PRAGMA table_info(projects)").fetchall()
        ]
        if "git_remote" not in cols:
            gdb.conn.execute("ALTER TABLE projects ADD COLUMN git_remote TEXT")
            gdb.conn.commit()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# v3.7.0 (M1) — automatic, non-breaking DATA self-heal at server startup
# ---------------------------------------------------------------------------
#
# Users must never run a manual command after upgrading, even for a big
# upgrade. This migrator runs at server startup (and on `codevira init`) and is:
#
#   * idempotent   — a per-project ledger records which named migrations ran;
#                    each runs at most once.
#   * lock-safe    — a file lock guards the ledger, so two concurrent codevira
#                    processes (two IDE windows) can't double-apply.
#   * non-breaking — collision repair reuses decisions_store.repair_ids, which
#                    writes through the SAME exclusive-flock + atomic-replace
#                    that a normal append uses. A record() in another window is
#                    serialized against it; a concurrent read gets a consistent
#                    snapshot. No lost writes, no torn reads. (Verified: the
#                    write path locks — jsonl_store.append/rewrite_all.)
#   * non-destructive — decisions.jsonl is backed up before any rewrite.
#   * failure-isolated — a migration that raises is logged and left un-marked
#                    (retried next start); it never blocks server startup.
#
# It ONLY touches codevira-owned data files. IDE registration config is NOT
# migrated here — that file is written concurrently by the IDE and can't be
# lock-controlled, so a silent background rewrite could race and corrupt it.
# Registration is healed surgically by init/setup instead (M2).

_LEDGER_NAME = "migration_ledger.json"


def _ledger_path() -> Path:
    """Ledger lives beside decisions.jsonl (the per-project data dir)."""
    from mcp_server.storage import paths as store_paths

    return store_paths.decisions_path().parent / _LEDGER_NAME


def _load_ledger(path: Path) -> dict:
    if not path.is_file():
        return {"applied": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("applied"), list):
            return {"applied": []}
        return data
    except (json.JSONDecodeError, OSError):
        return {"applied": []}


def _save_ledger(path: Path, ledger: dict) -> None:
    from mcp_server.storage.atomic import atomic_write_text

    atomic_write_text(path, json.dumps(ledger, indent=2, sort_keys=True))


def _mig_v370_repair_collisions(project_root: Path) -> bool:
    """Heal any PRE-3.7.0 base-id collisions (a shared repo whose decisions.jsonl
    already carries two records minted with the same id — one is silently
    shadowed on read until repaired).

    Backup-first, then reuse ``decisions_store.repair_ids(apply=True)`` —
    deterministic, idempotent, non-lossy, lock+atomic. Returns True if a repair
    was applied. New (post-upgrade) collisions are handled by the merge driver
    at merge time + the doctor check, not here — this is a one-time upgrade heal.
    """
    from mcp_server.storage import decisions_store
    from mcp_server.storage import paths as store_paths

    report = decisions_store.repair_ids(apply=False)
    if not report.get("changed"):
        return False  # clean store — nothing to heal

    src = store_paths.decisions_path()
    backup = src.with_name(src.name + ".bak-pre-v370")
    if src.is_file() and not backup.exists():
        shutil.copy2(src, backup)

    decisions_store.repair_ids(apply=True)
    return True


#: Entries that are DERIVED (rebuildable) or purely centralized bookkeeping.
#: Everything else in a store belongs in the repo — that includes files a
#: hardcoded memory list would miss: checkpoints/, learned_weights.json,
#: working_archived/, neighborhoods.yaml, affordances.yaml,
#: induction_proposals.jsonl, pending_conflicts.jsonl, decisions.jsonl.bak-*.
#:
#: Defining it by EXCLUSION, in one place, is deliberate. An earlier revision
#: had a 10-name allowlist for recovery and a separate ".jsonl/.yaml top-level"
#: rule for the deletion guard. The two disagreed, so `prune --legacy`
#: permanently deleted checkpoints/, learned_weights.json and working_archived/
#: (documented as canonical, team-shareable) — and a name in neither set could
#: wedge the guard shut forever while telling the user to run a recovery that
#: would never restore it. Both sides now read this single definition, so they
#: cannot drift apart again.
_DERIVED_OR_CENTRAL = frozenset(
    {"graph", "codeindex", "logs", "metadata.json", ".registered"}
)


def belongs_in_repo(src: Path) -> list[Path]:
    """Entries in ``src`` that belong in a project's in-repo ``.codevira/``.

    Excludes derived/centralized artifacts (see ``_DERIVED_OR_CENTRAL``) and
    transient lock files. Used by BOTH the recovery migration (what to restore)
    and ``cleanup_legacy_dir`` (what must exist in-repo before deleting a
    backup), so the two can never disagree about what is precious.
    """
    try:
        entries = list(src.iterdir())
    except OSError:
        return []
    return [
        e
        for e in entries
        if e.name not in _DERIVED_OR_CENTRAL and not e.name.endswith(".lock")
    ]


def _mig_v371_recover_orphaned_memory(project_root: Path) -> bool:
    """Restore memory stranded by the pre-3.7.1 centralization migration.

    That migration renamed ``<project>/.codevira/`` to ``.codevira.migrated/``
    while the read path (``storage/paths.py::codevira_dir()``) only ever looks
    at ``<project>/.codevira/`` — so every decision went invisible.

    Recovery therefore restores INTO THE IN-REPO STORE, which is where the
    memory layer actually reads. (An earlier revision copied into the
    centralized dir instead — the same dead end that caused the bug, so it
    recovered nothing.) Both stranding sites are checked:

      * ``<project>/.codevira.migrated/`` — the renamed original
      * the centralized dir — where the ineffective v3.7.1 copy landed

    Never overwrites a file that already exists in-repo: a live store always
    wins over a stale backup, so this is safe to re-run and cannot clobber
    newer work. Runs automatically at server start. Returns True if anything
    was restored.
    """
    in_repo = project_root / ".codevira"

    sources: list[Path] = []
    orphan = project_root / ".codevira.migrated"
    if orphan.is_dir():
        sources.append(orphan)
    try:
        from mcp_server.paths import _sanitize_path_key, get_global_home

        centralized = get_global_home() / "projects" / _sanitize_path_key(project_root)
        if centralized.is_dir():
            sources.append(centralized)
    except Exception:  # noqa: BLE001 — best effort
        pass
    if not sources:
        return False

    restored: list[str] = []
    for src in sources:
        is_central = src != orphan
        for entry in belongs_in_repo(src):
            # v3.7.1: never fabricate an in-repo config.yaml from the
            # CENTRALIZED dir. opt_in.py states a config.yaml is written ONLY by
            # explicit init — creating one here would silently mark a
            # centralized-only project as initialized, changing binding
            # decisions. A config.yaml inside .codevira.migrated/ is different:
            # that WAS an in-repo store, so restoring it is correct.
            if is_central and entry.name == "config.yaml":
                continue
            dst = in_repo / entry.name
            if dst.exists():
                continue  # live in-repo store wins — never clobber
            try:
                in_repo.mkdir(parents=True, exist_ok=True)
                if entry.is_dir():
                    shutil.copytree(entry, dst)
                else:
                    shutil.copy2(entry, dst)
                restored.append(entry.name)
            except OSError as e:  # noqa: PERF203 — per-file best effort
                logger.warning("Could not restore %s: %s", entry, e)

    if restored:
        logger.warning(
            "Restored %d stranded memory file(s) for %s into %s: %s",
            len(restored),
            project_root,
            in_repo,
            ", ".join(sorted(restored)),
        )
    return bool(restored)


def _mig_v370_merge_driver(project_root: Path) -> bool:
    """Self-install the decision-log git merge driver so future cross-engineer
    id collisions resolve automatically on merge/rebase. Idempotent; no-op
    outside a git repo.
    """
    from mcp_server.cli_repair import install_merge_driver

    install_merge_driver(project_root)
    return True


def _mig_v401_rebuild_import_edges(project_root: Path) -> bool:
    """Rebuild the code graph once, for projects whose import edges are missing.

    Before 4.0.1, import resolution gated every import on a package set that
    fell back to a hardcoded ``["src"]``, so any project not laid out that way
    built ZERO import edges — ``get_impact`` answered "blast radius 0" for every
    file (D00013N). The resolver is fixed, but a graph already on disk stays
    edgeless until something rebuilds it, and telling users to run
    ``codevira index --full`` themselves would leave the fix unapplied for
    everyone who never reads a release note.

    SELF-GUARDING, deliberately narrow: it only fires when the graph has nodes
    but no ``imports`` edges — exactly the broken shape. A healthy graph, an
    empty graph, and a genuinely edgeless project (a single-file repo) all
    no-op, so this never costs a rebuild it doesn't owe. Runs on a daemon
    thread, so startup is never blocked by it.
    """
    import sqlite3

    from mcp_server.paths import get_graph_dir

    try:
        db_path = get_graph_dir() / "graph.db"
        if not db_path.is_file():
            return False  # nothing indexed yet; auto_init handles first index
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            nodes = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
            imports = conn.execute(
                "SELECT COUNT(*) FROM edges WHERE kind = 'imports'"
            ).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as e:
        logger.debug("v401 import-edge check skipped (%s)", e)
        return False

    if nodes == 0 or imports > 0:
        return False  # empty or already healthy — nothing owed

    logger.info(
        "v4.0.1: graph has %d nodes but no import edges — rebuilding in the "
        "background so get_impact works (was D00013N)",
        nodes,
    )
    try:
        from indexer.index_codebase import start_background_full_index

        start_background_full_index()
    except Exception as e:  # noqa: BLE001 — never block startup on a reindex
        logger.warning("v401 background reindex could not start: %s", e)
        return False
    return True


def _mig_v370_dedupe_registration(project_root: Path) -> bool:
    """Remove a stale per-project `codevira` IDE entry left by a pre-3.7 init —
    but ONLY when a global codevira entry already exists (non-orphaning).

    This is the ONE registration action safe to do silently at startup: it
    touches only project-local config files (low-write, not the IDE's own
    heavily-written global state), edits are surgical + atomic, and it can never
    leave a user with no server. Creating the global entry is NOT done here —
    that write is handled by init/setup, where it isn't racing the IDE.
    """
    from mcp_server.ide_inject import heal_stale_registration

    heal_stale_registration(project_root, require_global=True)
    return True


def _mig_v380_worktree_memory_merge(project_root: Path) -> bool:
    """Fold a git worktree's OWN ``.codevira/`` into the MAIN worktree's store.

    4.0 (D00012A) routes a worktree's memory to the main worktree's
    ``.codevira/``, so a worktree's *pre-existing* local store would be
    orphaned (written by an older codevira, no longer read). This migrates it:

      * record-level UNION for every ``*.jsonl`` (the exact union the git merge
        driver uses — ``_union_dedup`` + ``id_repair.normalize`` on the decision
        log), so worktree decisions are folded into main without loss or dupes;
      * file-copy for any non-jsonl memory file main lacks (never ``config.yaml``
        — main owns that);
      * then RENAME the worktree store to ``.codevira.premerge-<ts>`` — a
        NON-DESTRUCTIVE backup (never delete the only copy; honors D00011Z) that
        also stops re-detection.

    No-op for a normal checkout or an empty/absent local store. Lives in
    ``_ALWAYS_RERUN`` because the ledger now sits in the (shared) main store, so
    each worktree must get a chance to run; the rename makes it self-guarding.
    """
    from mcp_server.storage.paths import _main_worktree_root

    main_root = _main_worktree_root(project_root)
    if main_root == project_root:
        return False  # not a linked worktree — nothing to do

    wt_store = project_root / ".codevira"
    main_store = main_root / ".codevira"
    try:
        if not wt_store.is_dir() or wt_store.resolve() == main_store.resolve():
            return False
    except OSError:
        return False

    from mcp_server.cli_repair import _union_dedup
    from mcp_server.storage import id_repair, jsonl_store

    found_records = False
    main_store.mkdir(parents=True, exist_ok=True)

    for src in sorted(wt_store.glob("*.jsonl")):
        wt_recs, wt_bad = jsonl_store.read_records_and_malformed(src)
        if not wt_recs and not wt_bad:
            continue
        if wt_recs:
            found_records = True
        dst = main_store / src.name
        main_recs, main_bad = (
            ([], [])
            if not dst.exists()
            else jsonl_store.read_records_and_malformed(dst)
        )
        combined = _union_dedup(main_recs, wt_recs)
        if src.name == "decisions.jsonl":
            combined = id_repair.normalize(combined)["records"]
        lines = [
            json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in combined
        ]
        for bad in [*main_bad, *wt_bad]:
            if bad not in lines:
                lines.append(bad)
        new_text = ("\n".join(lines) + "\n") if lines else ""
        if not dst.exists() or dst.read_text(encoding="utf-8") != new_text:
            dst.write_text(new_text, encoding="utf-8")

    if not found_records:
        return False  # empty worktree store — leave it untouched

    # non-jsonl memory files main lacks (skip config.yaml — main owns it)
    for src in wt_store.iterdir():
        if src.suffix == ".jsonl" or src.name == "config.yaml":
            continue
        dst = main_store / src.name
        if dst.exists():
            continue
        try:
            shutil.copytree(src, dst) if src.is_dir() else shutil.copy2(src, dst)
        except OSError as e:  # noqa: PERF203 — per-file best effort
            logger.warning("worktree merge: could not copy %s: %s", src, e)

    try:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = project_root / f".codevira.premerge-{ts}"
        wt_store.rename(backup)
        logger.warning(
            "Merged worktree memory %s -> %s; original backed up at %s",
            wt_store,
            main_store,
            backup,
        )
    except OSError as e:
        logger.warning("worktree merge: backup rename failed for %s: %s", wt_store, e)

    return True


#: Roadmap-adoption problems already reported by THIS process (one warning per
#: kind and file, not one per tool call).
_ROADMAP_WARNED: set[str] = set()

_ROADMAP_MOVED_SUFFIX = ".moved-into-project"


def _warn_roadmap_once(kind: str, central: Path, message: str, *args: object) -> None:
    """Log a roadmap-adoption warning at most once per process per file."""
    key = f"{kind}:{central}"
    if key in _ROADMAP_WARNED:
        return
    _ROADMAP_WARNED.add(key)
    logger.warning(message, *args)


def _fsync_dir(directory: Path) -> None:
    """Best-effort fsync of a directory so a rename inside it is durable."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # some filesystems (and Windows) cannot fsync a directory
    finally:
        os.close(fd)


def _unused_backup_path(dest: Path) -> Path:
    """``roadmap.yaml.before-adoption``, else ``.1``, ``.2`` ... — never an existing file."""
    base = dest.with_name(dest.name + ".before-adoption")
    candidate = base
    n = 0
    while os.path.lexists(candidate):
        n += 1
        candidate = base.with_name(f"{base.name}.{n}")
    return candidate


def adopt_centralized_roadmap(
    project_root: Path | None = None, *, lock_held: bool = False
) -> str:
    """Adopt a roadmap that lives in the centralized dir into ``<project>/.codevira/``.

    Until 4.3.0 the roadmap was read and written at ``get_data_dir()/roadmap.yaml``,
    i.e. ``~/.codevira/projects/<key derived from the absolute path>/``. Rename the
    folder and the key changed, so the roadmap was silently replaced by the
    placeholder written in-project at init. The roadmap now always lives at
    ``storage.paths.roadmap_path()``; this moves an existing centralized one there,
    ONCE and NON-DESTRUCTIVELY (D00011Z):

    * the centralized file is the one users have been reading and writing, so it
      wins; a differing in-project file is first kept as
      ``roadmap.yaml.before-adoption`` (numbered suffix, never overwritten);
    * the in-project file is written atomically and fsynced BEFORE the
      centralized one is renamed to ``roadmap.yaml.moved-into-project`` (never
      deleted), so a crash in between loses nothing and a rerun converges;
    * once the ``.moved-into-project`` file exists a new centralized
      ``roadmap.yaml`` (an older codevira still running) is never adopted — it is
      only reported, once per process;
    * only the MAIN checkout's own centralized dir (key of its own path) is
      considered, never a worktree's or another project's.

    Runs under the roadmap lock (pass ``lock_held=True`` when the caller already
    holds it). Never raises for an ordinary failure.

    Returns ``"adopted"``, ``"none"`` (nothing to do), ``"stale"`` (an old process
    recreated the file; ignored), ``"unreadable"`` (centralized file is not a YAML
    mapping; both files left alone) or ``"failed"``.
    """
    try:
        return _adopt_centralized_roadmap(project_root, lock_held)
    except Exception as e:  # noqa: BLE001 — adoption must never block a tool or startup
        logger.warning("roadmap adoption failed (will retry next access): %s", e)
        return "failed"


def _adopt_centralized_roadmap(project_root: Path | None, lock_held: bool) -> str:
    from mcp_server.paths import (
        _sanitize_path_key,
        get_global_home,
        get_project_root,
        is_invalid_project_root,
    )
    from mcp_server.storage import atomic
    from mcp_server.storage import paths as store_paths

    root = Path(project_root) if project_root is not None else get_project_root()
    main_root = store_paths._main_worktree_root(root)
    # A vanished root has nothing to adopt into, and taking the lock would
    # recreate it.
    if is_invalid_project_root(main_root) or not main_root.is_dir():
        return "none"
    central_dir = get_global_home() / "projects" / _sanitize_path_key(main_root)
    central = central_dir / "roadmap.yaml"
    # The centralized dir must be a real store (config.yaml): otherwise the
    # data dir was the in-repo one and this file is not what users were reading.
    if not central.is_file() or not (central_dir / "config.yaml").is_file():
        return "none"

    dest = store_paths.roadmap_path(root)
    # Same sidecar lock tools.roadmap._roadmap_lock_path() takes.
    lock = (
        contextlib.nullcontext()
        if lock_held
        else atomic.file_lock(dest.with_suffix(dest.suffix + ".lock"))
    )
    with lock:
        if not central.is_file():  # another process finished while we waited
            return "none"
        moved = central_dir / (central.name + _ROADMAP_MOVED_SUFFIX)
        if moved.exists():
            _warn_roadmap_once(
                "stale",
                central,
                "A roadmap was already moved into the project, but %s exists "
                "again (an older codevira still running?). Keeping %s and "
                "ignoring it.",
                central,
                dest,
            )
            return "stale"

        import yaml

        raw = central.read_bytes()
        try:
            parsed = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            parsed = None
        if not isinstance(parsed, dict):
            _warn_roadmap_once(
                "unreadable",
                central,
                "Not adopting %s: it is not a readable YAML mapping. Leaving it "
                "and %s untouched.",
                central,
                dest,
            )
            return "unreadable"

        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            current: bytes | None = dest.read_bytes()
        except FileNotFoundError:
            current = None
        if current is not None and current != raw:
            atomic.atomic_write_bytes(_unused_backup_path(dest), current)
        atomic.atomic_write_bytes(dest, raw)  # fsynced, then atomically renamed
        _fsync_dir(dest.parent)
        try:
            os.replace(central, moved)
        except OSError as e:
            _warn_roadmap_once(
                "failed",
                central,
                "Adopted %s into %s but could not rename it to %s (%s); will retry.",
                central,
                dest,
                moved,
                e,
            )
            return "failed"
        _fsync_dir(central_dir)
        logger.info("Moved roadmap %s -> %s", central, dest)
        return "adopted"


def _mig_v430_adopt_centralized_roadmap(project_root: Path) -> bool:
    """Startup hook for :func:`adopt_centralized_roadmap` (self-guarding, cheap)."""
    return adopt_centralized_roadmap(project_root) == "adopted"


def _mig_v430_prune_worktree_registry(project_root: Path) -> bool:
    """Startup hook for :func:`mcp_server.worktree_registry.run_registry_cleanup`.

    Removes what git worktrees left in ``~/.codevira`` before 4.3.0: top-level
    project dirs that hold only rebuildable cache, and ``global.db`` rows for
    worktrees or vanished paths. Never touches memory. Throttled to once a day
    and idempotent, so it is cheap to run on every start. The project being
    started is always protected.
    """
    from mcp_server.paths import _sanitize_path_key, project_identity_root
    from mcp_server.worktree_registry import run_registry_cleanup

    protect = {_sanitize_path_key(project_identity_root(project_root))}
    try:
        from mcp_server.paths import get_data_dir

        protect.add(get_data_dir().name)
    except Exception:  # noqa: BLE001 -- the key above is the fallback
        pass
    out = run_registry_cleanup(protect_slugs=protect)
    removed = out.get("removed") or {}
    return bool(removed.get("dirs") or removed.get("rows"))


# Ordered ledger of named startup migrations. APPEND new entries; never rename
# or renumber an existing one — the name is the idempotency key.
#: Migrations that must run on EVERY start, never sealed by the ledger. They
#: are cheap, idempotent and self-guarding (they no-op when there is nothing to
#: do), and they heal conditions that can first appear long after the upgrade.
_ALWAYS_RERUN = frozenset(
    {
        "v371_recover_orphaned_memory",
        "v380_worktree_memory_merge",
        "v430_adopt_centralized_roadmap",
        "v430_prune_worktree_registry",
    }
)

_STARTUP_MIGRATIONS = (
    # Runs FIRST: restore memory stranded by the pre-3.7.1 centralization
    # migration before any other migration reads the store.
    ("v371_recover_orphaned_memory", _mig_v371_recover_orphaned_memory),
    # Then fold any worktree-local store into the main worktree's store, so the
    # collision repair below operates on the fully-merged decision log.
    ("v380_worktree_memory_merge", _mig_v380_worktree_memory_merge),
    # Then move a pre-4.3.0 centralized roadmap into the project (it moves with
    # the folder, centralized copies do not). Runs every start: an older codevira
    # can recreate the centralized file after the move.
    ("v430_adopt_centralized_roadmap", _mig_v430_adopt_centralized_roadmap),
    # Then tidy ~/.codevira of what git worktrees left behind (cache-only dirs,
    # registry rows). Throttled + idempotent; never deletes memory.
    ("v430_prune_worktree_registry", _mig_v430_prune_worktree_registry),
    ("v370_repair_collisions", _mig_v370_repair_collisions),
    ("v370_merge_driver", _mig_v370_merge_driver),
    ("v370_dedupe_registration", _mig_v370_dedupe_registration),
    # Last: a background reindex for graphs left edgeless by the pre-4.0.1
    # import resolver. Self-guarding, so it costs nothing on a healthy graph.
    ("v401_rebuild_import_edges", _mig_v401_rebuild_import_edges),
)


def run_startup_migrations(project_root: Path | None = None) -> dict:
    """Run every not-yet-applied startup migration. Automatic + non-breaking.

    Called at server startup and by ``codevira init``. Ledger-gated (each named
    migration runs at most once per project) and lock-protected (concurrent
    processes can't race). A migration that raises is logged and left un-marked
    so it retries next start; it NEVER blocks startup.

    Returns ``{"applied": [names run this call], "ledger": [all applied names]}``.
    """
    from mcp_server.storage.atomic import file_lock

    if project_root is None:
        try:
            from mcp_server.paths import get_project_root

            project_root = get_project_root()
        except Exception as e:
            logger.warning("run_startup_migrations: no project root (%s)", e)
            return {"applied": [], "ledger": []}

    # Opt-in gate (v3.7.0, D1-D4): startup migrations write a ledger into the
    # project's .codevira/. Skip for a project the user never `codevira init`-ed
    # so codevira doesn't adopt it at server startup. A fresh init has nothing
    # to migrate anyway, so gating is a no-op for the init caller.
    try:
        from mcp_server.opt_in import activation_allowed

        if not activation_allowed(project_root):
            return {"applied": [], "ledger": []}
    except Exception as e:  # noqa: BLE001 — fail-open, never block startup
        logger.debug("run_startup_migrations opt-in check skipped: %s", e)

    applied_now: list[str] = []
    try:
        ledger_path = _ledger_path()
        lock_path = ledger_path.parent / (_LEDGER_NAME + ".lock")
        with file_lock(lock_path, exclusive=True):
            ledger = _load_ledger(ledger_path)
            done = set(ledger.get("applied", []))
            for name, fn in _STARTUP_MIGRATIONS:
                if name in done and name not in _ALWAYS_RERUN:
                    continue
                try:
                    fn(project_root)
                except Exception as e:  # failure-isolated: retry next boot
                    logger.warning(
                        "startup migration %s failed (will retry next start): %s",
                        name,
                        e,
                    )
                    continue
                # v3.7.1: never SEAL a self-guarding recovery. The ledger was
                # appended even when a migration returned False (recovered
                # nothing) — and since the ledger is the idempotency key, the
                # recovery could never run again. A user whose memory became
                # strandable only later would then never be healed.
                if name in _ALWAYS_RERUN:
                    continue
                ledger.setdefault("applied", []).append(name)
                applied_now.append(name)
            if applied_now:
                _save_ledger(ledger_path, ledger)
            return {"applied": applied_now, "ledger": ledger.get("applied", [])}
    except Exception as e:
        # A lock/ledger failure must never crash startup.
        logger.warning("run_startup_migrations skipped (non-fatal): %s", e)
        return {"applied": applied_now, "ledger": []}
