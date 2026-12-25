"""
cli_export.py — `codevira export <target>` + shared backup helper.

2026-05-18 v2.1.2 Item 3:

Two entry points share one implementation:
  1. `codevira export decisions [--format json|sql] [--out PATH]`
     — standalone backup command. Closes Report 1 §7 gap.
  2. `_auto_export_before_destructive(...)` — called by `codevira reset`
     BEFORE any wipe of graph/ so decisions are never silently destroyed
     (Report 1 §3.2 + your earlier "heal is dangerous" feedback).

Format choices:
  - **json** (default): list of decision dicts. Human-readable, jq-friendly.
    Includes decisions + sessions + outcomes + preferences + learned_rules.
    v3.3.0: sourced from the canonical ``.codevira/*.jsonl`` store, with a
    per-table fallback to the legacy graph.db for pre-v3 projects. graph.db
    is no longer required for a JSON export.
  - **sql**: full SQL dump via SQLite's `iterdump()`. Replay against an
    empty graph.db to fully reconstruct (preserves FK relationships).
    Legacy-only: dumps graph.db, NOT the v3.x JSONL store — so it refuses
    whenever the JSONL store holds rows graph.db lacks.

Per-target tables exported:
  - `decisions` → always
  - `sessions` → always (FK parent for decisions)
  - `outcomes` → always (linked to decisions)
  - `preferences` → always
  - `learned_rules` → always
  - `phases` (roadmap) → always when present
  - `nodes`, `edges`, `symbols`, `call_edges`, `file_hashes` → only if --target=all

Failure-mode policy (P4 + P9):
  - Missing graph.db → clear error + non-zero exit
  - Malformed table → log warning, skip that table, continue
  - Output file unwritable → clear error before any partial write
"""

from __future__ import annotations

import json
import os
import sys
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from mcp_server.storage.atomic import read_text_tolerant


# Tables we always export when target=decisions (and they exist).
_DECISION_TABLES = (
    "sessions",
    "decisions",
    "outcomes",
    "preferences",
    "learned_rules",
    "phases",
)

# Tables included only when target=all (the full-state export).
_FULL_STATE_TABLES = (
    *_DECISION_TABLES,
    "nodes",
    "edges",
    "symbols",
    "call_edges",
    "file_hashes",
)


def _resolve_graph_db_path() -> Path:
    """Return the current project's graph.db path, validated to exist."""
    from mcp_server.paths import get_data_dir

    p = get_data_dir() / "graph" / "graph.db"
    if not p.is_file():
        raise FileNotFoundError(
            f"No graph.db at {p}. Has this project been initialized? "
            f"Run `codevira init` first."
        )
    return p


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    """Defensive check — schema may drift across codevira versions."""
    try:
        cur = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        )
        return cur.fetchone() is not None
    except Exception:
        return False


def _dump_table_as_json(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    """Read every row of `table` and return a list of dicts. Safe to call
    on missing/malformed tables — returns [] and logs a warning to stderr.
    """
    if not _table_exists(conn, table):
        return []
    try:
        cur = conn.execute(f"SELECT * FROM {table}")
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            # 2026-05-18 v2.1.2 Item 5 alignment: coerce known bool-shaped
            # INTEGER columns to actual bool for cleaner JSON.
            for bool_col in ("do_not_revert", "is_public"):
                if bool_col in d:
                    d[bool_col] = bool(d[bool_col])
            rows.append(d)
        return rows
    except Exception as exc:  # noqa: BLE001
        print(
            f"[export] warning: failed to dump table {table!r}: {exc}",
            file=sys.stderr,
        )
        return []


def _roadmap_phase_rows(roadmap_file: Path) -> list[dict[str, Any]] | None:
    """Rows for the ``phases`` table, read from the roadmap file.

    One row per phase (current, upcoming, deferred, completed) with a ``state``
    field. Returns ``None`` when there is no usable roadmap (missing or not a
    YAML mapping) so the caller keeps the legacy sqlite fallback. Read-only:
    nothing is written, unlike ``tools.roadmap._load_roadmap``.
    """
    import yaml

    if not roadmap_file.is_file():
        return None
    try:
        raw = yaml.safe_load(read_text_tolerant(roadmap_file))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict):
        return None

    from mcp_server.tools.roadmap import _normalize_roadmap

    data = _normalize_roadmap(raw)
    rows: list[dict[str, Any]] = [{**data["current_phase"], "state": "current"}]
    for key, state in (
        ("upcoming_phases", "upcoming"),
        ("deferred", "deferred"),
        ("completed_phases", "completed"),
    ):
        rows.extend({**phase, "state": state} for phase in data[key])
    return rows


def export_decisions_to_path(
    out_path: Path,
    *,
    format: str = "json",
    target: str = "decisions",
) -> dict[str, Any]:
    """Write export to `out_path`. Returns a summary dict.

    Args:
        out_path: destination file. Parent directory will be created.
        format: "json" or "sql".
        target: "decisions" (default — decisions+sessions+outcomes+prefs+
                rules+phases) or "all" (above + nodes/edges/symbols/etc).

    Returns: {"path": str, "format": format, "tables": {name: count}, "bytes": N}
    """
    if format not in ("json", "sql"):
        raise ValueError(f"format must be 'json' or 'sql', got {format!r}")
    if target not in ("decisions", "all"):
        raise ValueError(f"target must be 'decisions' or 'all', got {target!r}")

    # v3.3.0: the canonical store is .codevira/*.jsonl; graph.db is a
    # derived index. JSON exports prefer JSONL per-table and only fall
    # back to graph.db (legacy pre-v3 projects, or tables with no JSONL
    # equivalent like `phases`). SQL format remains a graph.db dump, and
    # graph-tier tables (target=all) only exist in graph.db — so graph.db
    # is required for those paths, optional for plain JSON exports.
    from mcp_server.storage import paths as storage_paths
    from mcp_server.storage.jsonl_store import read_all as _jsonl_read_all

    jsonl_sources: dict[str, Path] = {
        "decisions": storage_paths.decisions_path(),
        "sessions": storage_paths.sessions_path(),
        "outcomes": storage_paths.outcomes_path(),
        "preferences": storage_paths.preferences_path(),
        "learned_rules": storage_paths.learned_rules_path(),
    }

    graph_db_path: Path | None
    try:
        graph_db_path = _resolve_graph_db_path()
    except FileNotFoundError:
        if format == "sql" or target == "all":
            raise
        graph_db_path = None  # JSON + decisions tier: JSONL alone is fine.

    # The export can run before any server start: make sure a pre-4.3.0
    # centralized roadmap is in the project before the `phases` table reads it.
    from mcp_server.migrate import adopt_centralized_roadmap

    adopt_centralized_roadmap()

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    conn: sqlite3.Connection | None = None
    if graph_db_path is not None:
        # Open in read-only mode so a concurrent indexer write can't be
        # blocked. SQLite URI form is required for read-only.
        uri = f"file:{graph_db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row

    tables_to_dump = _DECISION_TABLES if target == "decisions" else _FULL_STATE_TABLES
    summary: dict[str, Any] = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_db": str(graph_db_path) if graph_db_path else None,
        "source_jsonl_dir": str(storage_paths.codevira_dir()),
        "format": format,
        "target": target,
        "tables": {},
        "table_sources": {},
    }

    try:
        if format == "json":
            payload = {
                "schema_version": 2,
                "exported_at": summary["exported_at"],
                "source_db": summary["source_db"],
                "source_jsonl_dir": summary["source_jsonl_dir"],
                "target": target,
                "tables": {},
                "table_sources": {},
            }
            for table in tables_to_dump:
                jsonl_path = jsonl_sources.get(table)
                roadmap_rows = (
                    _roadmap_phase_rows(storage_paths.roadmap_path())
                    if table == "phases"
                    else None
                )
                if jsonl_path is not None and jsonl_path.is_file():
                    rows = _jsonl_read_all(jsonl_path)
                    source = "jsonl"
                elif roadmap_rows is not None:
                    rows = roadmap_rows
                    source = "roadmap"
                elif conn is not None:
                    rows = _dump_table_as_json(conn, table)
                    source = "sqlite-legacy"
                else:
                    rows = []
                    source = "missing"
                payload["tables"][table] = rows
                payload["table_sources"][table] = source
                summary["tables"][table] = len(rows)
                summary["table_sources"][table] = source
            # v3.0.0 round-3: shared atomic-write helper (was a fixed
            # ``.tmp`` suffix — same race shape as the manifest bug).
            from mcp_server.storage.atomic import atomic_write_text

            atomic_write_text(
                out_path,
                json.dumps(payload, indent=2, default=str),
            )

        elif format == "sql":
            assert conn is not None  # sql format re-raised on missing graph.db
            # The dump reads graph.db, whose decision-tier tables v3+ never
            # writes (D000002). Refuse before writing anything when the
            # canonical JSONL store holds rows the dump would leave out —
            # otherwise this reports ✓ over a "backup" with 0 decisions.
            gaps = []
            for table in tables_to_dump:
                jsonl_path = jsonl_sources.get(table)
                if jsonl_path is None or not jsonl_path.is_file():
                    continue
                canonical = len(_jsonl_read_all(jsonl_path))
                in_db = 0
                if _table_exists(conn, table):
                    in_db = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if canonical > in_db:
                    gaps.append(
                        f"{table}: {canonical} in {jsonl_path.parent.name}/"
                        f"{jsonl_path.name}, {in_db} in graph.db"
                    )
            if gaps:
                raise ValueError(
                    "--format sql dumps the legacy graph.db, which is missing "
                    "rows from the canonical store ("
                    + "; ".join(gaps)
                    + "). The SQL file would not be a backup of them. "
                    f"Use `codevira export {target} --format json` instead."
                )
            # SQL dump preserves schema + FK relationships. iterdump
            # yields every CREATE / INSERT in one stream — we stream
            # to a unique tmp file (mkstemp) and rename into place so
            # large exports don't have to fit in memory and concurrent
            # invocations can't race on the rename target.
            import tempfile as _tempfile

            out_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = _tempfile.mkstemp(
                prefix=f".{out_path.name}.",
                suffix=".tmp",
                dir=str(out_path.parent),
            )
            tmp = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"-- codevira export ({summary['exported_at']})\n")
                f.write(f"-- source: {graph_db_path}\n")
                f.write(f"-- target: {target}\n\n")
                f.write("BEGIN TRANSACTION;\n")
                for line in conn.iterdump():
                    # Filter by target: when target=decisions, skip
                    # CREATE/INSERT for tables not in our target list.
                    if target == "decisions":
                        skip = False
                        for tbl in (
                            "nodes",
                            "edges",
                            "symbols",
                            "call_edges",
                            "file_hashes",
                        ):
                            if (
                                f'TABLE "{tbl}"' in line
                                or f"TABLE {tbl}" in line
                                or f'INSERT INTO "{tbl}"' in line
                                or f"INSERT INTO {tbl}" in line
                            ):
                                skip = True
                                break
                        if skip:
                            continue
                    f.write(line + "\n")
                f.write("COMMIT;\n")
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(str(tmp), str(out_path))
            # For SQL dumps, table counts are not directly available;
            # estimate via re-counting from the source.
            for table in tables_to_dump:
                if _table_exists(conn, table):
                    try:
                        cur = conn.execute(f"SELECT COUNT(*) FROM {table}")
                        summary["tables"][table] = cur.fetchone()[0]
                    except Exception:
                        summary["tables"][table] = 0
    finally:
        if conn is not None:
            conn.close()

    try:
        summary["bytes"] = out_path.stat().st_size
    except OSError:
        summary["bytes"] = 0
    summary["path"] = str(out_path)
    return summary


def auto_export_before_destructive(target_kind: str) -> Path | None:
    """Called by `codevira reset` (and deprecated `heal --graph/--all`)
    BEFORE the destructive op. Writes a timestamped backup to
    `<data_dir>/exports/<timestamp>-pre-<target_kind>.json`.

    Returns the export path on success, None on any failure (P9: never
    block the user-initiated destructive op even if backup fails — but
    the calling cmd_reset will refuse to proceed without `--no-backup`
    in that case).
    """
    try:
        from mcp_server.paths import get_data_dir

        data_dir = get_data_dir()
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        exports_dir = data_dir / "exports"
        out_path = exports_dir / f"{ts}-pre-{target_kind}.json"
        summary = export_decisions_to_path(out_path, format="json", target="decisions")
        return Path(summary["path"])
    except FileNotFoundError:
        # No graph.db exists yet — nothing to back up. Not an error.
        return None
    except Exception as exc:  # noqa: BLE001
        print(
            f"[export] auto-backup failed: {exc}\n"
            f"  Continuing without backup. Pass --no-backup to suppress this attempt.",
            file=sys.stderr,
        )
        return None


# ─── CLI entry point ──────────────────────────────────────────────────────


def cmd_export(
    target: str = "decisions",
    *,
    fmt: str = "json",
    out: str | None = None,
    dry_run: bool = False,
) -> int:
    """`codevira export <target>` command.

    Returns POSIX exit code (0 = success, 1 = error, 2 = nothing to export).
    """
    if target not in ("decisions", "all"):
        print(
            f"Error: target must be 'decisions' or 'all', got {target!r}.",
            file=sys.stderr,
        )
        return 1
    if fmt not in ("json", "sql"):
        print(
            f"Error: --format must be 'json' or 'sql', got {fmt!r}.",
            file=sys.stderr,
        )
        return 1

    # v3.3.0: graph.db is only mandatory for sql format / target=all
    # (graph-tier tables live nowhere else). JSON decision exports read
    # the canonical .codevira/*.jsonl store and need neither.
    graph_db_path: Path | None
    try:
        graph_db_path = _resolve_graph_db_path()
    except FileNotFoundError as e:
        if fmt == "sql" or target == "all":
            print(f"Error: {e}", file=sys.stderr)
            return 1
        graph_db_path = None
    except ValueError as e:
        # v3.0 hardening: get_data_dir refuses invalid project roots
        # ($HOME, system top-levels). Run from a real project directory.
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if graph_db_path is None:
        from mcp_server.storage.paths import codevira_dir

        if not codevira_dir().is_dir():
            print(
                "Error: nothing to export — no .codevira/ store and no "
                "graph.db. Run `codevira init` first.",
                file=sys.stderr,
            )
            return 2

    if out is None:
        from mcp_server.paths import get_data_dir

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        ext = "json" if fmt == "json" else "sql"
        out_path = get_data_dir() / "exports" / f"{ts}-{target}.{ext}"
    else:
        out_path = Path(out).expanduser().resolve()

    if dry_run:
        from mcp_server.storage.paths import codevira_dir

        print(f"  [dry-run] Would export {target} as {fmt} → {out_path}")
        print(f"  Source: {codevira_dir()} (canonical JSONL)")
        print(f"  Legacy fallback: {graph_db_path or 'none (no graph.db)'}")
        return 0

    try:
        summary = export_decisions_to_path(out_path, format=fmt, target=target)
    except Exception as exc:  # noqa: BLE001
        print(f"Error: export failed: {exc}", file=sys.stderr)
        return 1

    print(f"  ✓ Exported {target} as {fmt}")
    print(f"  Path: {summary['path']}")
    print(f"  Size: {summary['bytes']:,} bytes")
    print("  Tables:")
    for name, count in summary["tables"].items():
        source = summary.get("table_sources", {}).get(name, "")
        suffix = f"  ({source})" if source else ""
        print(f"    {name:<16} {count:>6} rows{suffix}")
    return 0
