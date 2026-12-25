from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import yaml

from indexer.treesitter_parser import (
    parse_file as ts_parse_file,
    get_language as ts_get_language,
    EXTENSION_MAP as TS_EXTENSION_MAP,
)
from indexer.sqlite_graph import SQLiteGraph
from indexer.imports import extract_imports
from indexer.exclusions import count_files, walk_project
from mcp_server._relpath import to_posix


def _infer_layer(file_path: str) -> str:
    path = file_path.lower()
    if any(x in path for x in ["/api/", "/controllers/", "/routers/", "/routes/"]):
        return "api"
    if any(x in path for x in ["/models/", "/db/", "/schemas/", "/orm/"]):
        return "database"
    if any(x in path for x in ["/services/", "/core/", "/logic/", "/usecases/"]):
        return "service"
    if any(x in path for x in ["/utils/", "/helpers/", "/common/"]):
        return "utility"
    if any(x in path for x in ["/frontend/", "/ui/", "/components/", "/views/"]):
        return "frontend"
    if "test" in path:
        return "test"
    return "core"


def _read_python_tree(file_path: str) -> tuple[ast.AST, str] | None:
    """Read and parse one Python file, or None if it cannot be.

    ``utf-8-sig`` drops a leading byte-order mark (Windows PowerShell 5.1 and
    some editors write one); ast.parse rejects the U+FEFF it would leave.
    """
    try:
        with open(file_path, "r", encoding="utf-8-sig") as f:
            source = f.read()
        return ast.parse(source), source
    except Exception:
        return None


def _docstring_from_tree(tree: ast.AST) -> str | None:
    try:
        doc = ast.get_docstring(tree)  # type: ignore[arg-type]
        if doc:
            return doc.splitlines()[0]
    except Exception:
        pass
    return None


def _public_symbols_from_tree(tree: ast.AST) -> list[str]:
    symbols = []
    for node in tree.body:  # type: ignore[attr-defined]
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            symbols.append(node.name)
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            symbols.append(node.name)
    return symbols


def _get_python_docstring(file_path: str) -> str | None:
    parsed = _read_python_tree(file_path)
    return _docstring_from_tree(parsed[0]) if parsed else None


def _get_python_public_symbols(file_path: str) -> list[str]:
    parsed = _read_python_tree(file_path)
    return _public_symbols_from_tree(parsed[0]) if parsed else []


def _get_python_symbols_detailed(file_path: str) -> list:
    """Extract Python symbols with call information for the call graph."""
    parsed = _read_python_tree(file_path)
    if not parsed:
        return []
    return _symbols_from_tree(*parsed)


def _symbols_from_tree(tree: ast.AST, source: str) -> list:
    from indexer.treesitter_parser import ParsedSymbol

    symbols = []
    try:
        source_lines = source.splitlines()

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("_"):
                    continue

                # Extract function calls within the body
                calls = []
                for child in ast.walk(node):
                    if isinstance(child, ast.Call):
                        if isinstance(child.func, ast.Name):
                            calls.append(child.func.id)
                        elif isinstance(child.func, ast.Attribute):
                            calls.append(child.func.attr)

                # Extract parameters
                params = []
                for arg in node.args.args:
                    param = {"name": arg.arg}
                    if arg.annotation:
                        try:
                            param["type"] = ast.unparse(arg.annotation)
                        except Exception:
                            pass
                    params.append(param)

                # Extract return type
                ret_type = None
                if node.returns:
                    try:
                        ret_type = ast.unparse(node.returns)
                    except Exception:
                        pass

                sig_line = (
                    source_lines[node.lineno - 1].strip()
                    if node.lineno <= len(source_lines)
                    else ""
                )
                doc = ast.get_docstring(node)

                sym = ParsedSymbol(
                    name=node.name,
                    kind="function",
                    signature_line=sig_line,
                    start_line=node.lineno,
                    end_line=node.end_lineno or node.lineno,
                    docstring=doc.splitlines()[0] if doc else None,
                    is_public=not node.name.startswith("_"),
                )
                # Attach extra fields
                sym.calls = calls  # type: ignore[attr-defined]
                sym.parameters = params  # type: ignore[attr-defined]
                sym.return_type = ret_type  # type: ignore[attr-defined]
                symbols.append(sym)

            elif isinstance(node, ast.ClassDef):
                if node.name.startswith("_"):
                    continue
                sig_line = (
                    source_lines[node.lineno - 1].strip()
                    if node.lineno <= len(source_lines)
                    else ""
                )
                doc = ast.get_docstring(node)
                methods = [
                    n.name
                    for n in node.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and not n.name.startswith("_")
                ]
                sym = ParsedSymbol(
                    name=node.name,
                    kind="class",
                    signature_line=sig_line,
                    start_line=node.lineno,
                    end_line=node.end_lineno or node.lineno,
                    docstring=doc.splitlines()[0] if doc else None,
                    is_public=not node.name.startswith("_"),
                    methods=methods,
                )
                sym.calls = []  # type: ignore[attr-defined]
                sym.parameters = []  # type: ignore[attr-defined]
                sym.return_type = None  # type: ignore[attr-defined]
                symbols.append(sym)
    except Exception:
        pass
    return symbols


def _analyze_file(
    file_path: str, project_root: str
) -> tuple[dict[str, Any], list] | None:
    """Parse one file ONCE and return ``(node_data, symbols)``.

    The node and its symbols used to come from separate parses (two for a
    Python file, a third for its imports); one parse feeds both here.
    Returns None when the file no longer exists.
    """
    abs_path = os.path.join(project_root, file_path)
    if not os.path.exists(abs_path):
        return None

    layer = _infer_layer(file_path)
    role = f"Handles {layer} logic."
    key_funcs: list[str] = []
    symbols: list = []

    ext = os.path.splitext(abs_path)[1].lower()

    lang = ts_get_language(ext)
    if lang:
        try:
            parsed = ts_parse_file(abs_path, lang)
            if parsed.module_docstring:
                role = parsed.module_docstring
            key_funcs = [s.name for s in parsed.symbols if s.is_public]
            symbols = parsed.symbols
        except Exception:
            pass
    elif ext == ".py":
        py = _read_python_tree(abs_path)
        if py:
            tree, source = py
            doc = _docstring_from_tree(tree)
            if doc:
                role = doc
            key_funcs = _public_symbols_from_tree(tree)
            symbols = _symbols_from_tree(tree, source)

    if not role.endswith("."):
        role += "."

    node = {
        "file_path": file_path,
        "role": role,
        "type": "component" if layer != "utility" else "utility",
        "layer": layer,
        "stability": "high" if layer == "database" else "medium",
        "key_functions": key_funcs,
        "connects_to": [],
        "rules": [],
        "tests": [],
        "do_not_revert": False,
        "auto_generated": True,
    }
    return node, symbols


def generate_graph_node(file_path: str, project_root: str) -> dict[str, Any]:
    analysis = _analyze_file(file_path, project_root)
    return analysis[0] if analysis else {}


# Skip dirs that commonly contain symlinks to system/OS directories,
# or are otherwise not user source code. Worktrees and nested checkouts are
# handled by ``indexer.exclusions``, shared with every other walker.
_SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".tox",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".codevira",
        ".codevira.migrated",
        "htmlcov",
        ".coverage",
        # macOS system paths that can appear via symlinks
        "Library",
        "System",
        "Applications",
    }
)


# path -> (mtime_ns, size, inode, sha256, hashed_at_ns). A long-lived server
# rescans the whole project on every save; without this every pass re-read
# every source file (2.2 s of a 3.5 s no-change pass on a 6k-file repo).
_HASH_CACHE: dict[str, tuple[int, int, int, str, int]] = {}
_HASH_CACHE_MAX = 200_000
_HASH_CACHE_LOCK = threading.Lock()
# Git's "racy" rule: a file modified this close to when it was hashed may
# change again within the same timestamp tick, so it is always re-read.
_RACY_NS = 2_000_000_000


def _file_sha256(abs_path: str) -> str | None:
    """SHA-256 of a file, re-read only when its size, mtime or inode changed."""
    try:
        st = os.stat(abs_path)
    except OSError:
        return None
    with _HASH_CACHE_LOCK:
        hit = _HASH_CACHE.get(abs_path)
    if (
        hit is not None
        and hit[0] == st.st_mtime_ns
        and hit[1] == st.st_size
        and hit[2] == st.st_ino
        and st.st_mtime_ns + _RACY_NS < hit[4]
    ):
        return hit[3]
    hashed_at = time.time_ns()
    h = hashlib.sha256()
    try:
        with open(abs_path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return None
    digest = h.hexdigest()
    with _HASH_CACHE_LOCK:
        if len(_HASH_CACHE) >= _HASH_CACHE_MAX:
            _HASH_CACHE.clear()
        _HASH_CACHE[abs_path] = (
            st.st_mtime_ns,
            st.st_size,
            st.st_ino,
            digest,
            hashed_at,
        )
    return digest


def walk_source_files(
    project_root: str,
    extensions: list[str],
    note: Callable[[str, str, str], None] | None = None,
    excluded_dirs: dict[str, int] | None = None,
) -> list[str]:
    """Relative paths of every source file under ``project_root``.

    Prunes (never descends into) the skip dirs above, worktrees and nested
    checkouts, via the shared matcher. ``note(path, verdict, reason)`` and
    ``excluded_dirs`` are the ``index --verbose`` diagnostics; passing them
    makes pruned directories get their files counted (a walk of their own),
    so a normal run pays nothing.
    """
    root = Path(project_root)
    ext_set = set(extensions)
    collected: list[str] = []

    def _pruned(path: str, why: str) -> None:
        if excluded_dirs is not None:
            excluded_dirs[why] = excluded_dirs.get(why, 0) + count_files(path)

    try:
        for dirpath, _dirs, filenames in walk_project(
            root,
            _SKIP_DIRS,
            on_pruned=_pruned if excluded_dirs is not None else None,
        ):
            for fname in filenames:
                suffix = os.path.splitext(fname)[1]
                rel = to_posix(os.path.relpath(os.path.join(dirpath, fname), root))
                if "node_modules" in rel or ".venv" in rel:
                    continue
                if suffix not in ext_set:
                    if note:
                        note(
                            rel,
                            "skipped",
                            f"unsupported extension: {suffix or '(none)'}",
                        )
                    continue
                collected.append(rel)
    except OSError:
        # The walk hit EINTR or a permission error at some level.
        pass
    return collected


_SYMBOL_COLUMNS = (
    "id, file_node_id, name, kind, signature, parameters, return_type, "
    "start_line, end_line, docstring, is_public, calls"
)


def _symbol_rows(fp: str, symbols: list) -> list[tuple]:
    file_node_id = f"file:{fp}"
    rows = []
    for sym in symbols:
        rows.append(
            (
                f"file:{fp}::{sym.name}",
                file_node_id,
                sym.name,
                sym.kind,
                sym.signature_line,
                json.dumps(getattr(sym, "parameters", [])),
                getattr(sym, "return_type", None),
                sym.start_line,
                sym.end_line,
                sym.docstring,
                sym.is_public,
                json.dumps(getattr(sym, "calls", [])),
            )
        )
    return rows


def generate_graph_sqlite(
    project_root: str,
    db_path: str | None = None,
    full: bool = False,
    collect_decisions: bool = False,
    force_paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build or update the project graph in ONE sqlite transaction.

    ``full=True`` (``codevira index --full``) wipes the graph and rebuilds
    every file. Otherwise the pass is incremental:

    * files that are new, whose content hash differs from ``file_hashes``, or
      that are named in ``force_paths`` are re-parsed;
    * files that are gone, or now excluded (worktrees, nested checkouts, skip
      dirs), are purged with their symbols and edges;
    * edges that depend on those files are recomputed, including the ones in
      files that did not change: calls are resolved by symbol name across the
      whole project, and imports resolve against which files exist.

    The result is identical to a full rebuild of the same tree; the tests
    check that with a randomized oracle. Nothing is written to
    ``file_hashes`` here. The caller stores ``result["file_hashes"]`` after
    this transaction has committed, so a failed pass never marks a file as
    indexed.
    """
    if not db_path:
        from mcp_server.paths import get_graph_dir

        db_path = str(get_graph_dir() / "graph.db")

    db = SQLiteGraph(db_path)
    try:
        return _generate(db, project_root, full, collect_decisions, force_paths)
    finally:
        db.close()


def _generate(
    db: SQLiteGraph,
    project_root: str,
    full: bool,
    collect_decisions: bool,
    force_paths: Iterable[str] | None,
) -> dict[str, Any]:
    decisions: list[dict[str, str]] = []
    excluded_dirs: dict[str, int] = {}

    def _note(path: str, verdict: str, reason: str) -> None:
        """Record one per-file decision for ``index --verbose``.

        Only called when the caller asked, so a normal walk over a large repo
        pays nothing. The walker is the only place that knows WHY a file was
        passed over, and a silent zero-node index is almost always one of
        these reasons.
        """
        if collect_decisions:
            decisions.append({"path": path, "verdict": verdict, "reason": reason})

    all_exts = list(TS_EXTENSION_MAP.keys()) + [".py"]
    current = sorted(
        walk_source_files(
            project_root,
            all_exts,
            note=_note if collect_decisions else None,
            excluded_dirs=excluded_dirs if collect_decisions else None,
        )
    )
    current_set = set(current)

    conn = db.conn
    stored_hashes = db.get_all_file_hashes()
    existing_ids = {
        row["id"] for row in conn.execute("SELECT id FROM nodes WHERE kind = 'file'")
    }
    if full:
        existing_ids = set()  # everything is wiped below

    # Which files to re-parse. Hashes are computed BEFORE parsing: if a file
    # changes in between, the stored hash is older than the parsed content and
    # the next pass redoes it; the other order would hide the change.
    forced = {to_posix(p) for p in force_paths or ()}
    hashes: dict[str, str] = {}
    to_process: list[str] = []
    for fp in current:
        digest = _file_sha256(os.path.join(project_root, fp))
        if digest is None:
            continue
        needs = (
            full
            or f"file:{fp}" not in existing_ids
            or fp in forced
            or stored_hashes.get(fp) != digest
        )
        if needs:
            hashes[fp] = digest
            to_process.append(fp)

    analyses: dict[str, tuple[dict[str, Any], list] | None] = {
        fp: _analyze_file(fp, project_root) for fp in to_process
    }

    nodes_added = 0
    nodes_updated = 0
    nodes_removed = 0
    symbols_added = 0
    files_added: list[str] = []
    affected_names: set[str] = set()

    conn.execute("BEGIN IMMEDIATE")
    try:
        if full:
            conn.execute("DELETE FROM nodes")  # cascades edges, symbols, call_edges

        # ---- Purge: files that are gone, or now excluded ------------------
        current_ids = {f"file:{fp}" for fp in current_set}
        for node_id in existing_ids - current_ids:
            for row in conn.execute(
                "SELECT name FROM symbols WHERE file_node_id = ?", (node_id,)
            ):
                affected_names.add(row["name"])
            nodes_removed += conn.execute(
                "DELETE FROM nodes WHERE id = ?", (node_id,)
            ).rowcount
        removed_paths = sorted(
            {fid[len("file:") :] for fid in existing_ids - current_ids}
            | (set(stored_hashes) - current_set)
        )

        # ---- Nodes and symbols for new / changed files --------------------
        processed: list[str] = []  # files whose node exists after this step
        added_paths: list[str] = []
        for fp in to_process:
            analysis = analyses[fp]
            node_id = f"file:{fp}"
            if analysis is None:
                # Vanished between the walk and the parse.
                _note(fp, "skipped", "parser returned no node")
                hashes.pop(fp, None)
                continue
            node_data, symbols = analysis
            key_funcs_json = json.dumps(node_data["key_functions"])
            row = conn.execute(
                "SELECT role, key_functions FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO nodes (id, kind, name, file_path, role, layer, "
                    "stability, type, key_functions, dependencies, rules, "
                    "do_not_revert) VALUES (?, 'file', ?, ?, ?, ?, ?, ?, ?, '[]', "
                    "'[]', ?)",
                    (
                        node_id,
                        Path(fp).name,
                        fp,
                        node_data["role"],
                        node_data["layer"],
                        node_data["stability"],
                        node_data["type"],
                        key_funcs_json,
                        1 if node_data.get("do_not_revert") else 0,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO node_autogen (node_id, role, "
                    "key_functions) VALUES (?, ?, ?)",
                    (node_id, node_data["role"], key_funcs_json),
                )
                nodes_added += 1
                files_added.append(fp)
                added_paths.append(fp)
                _note(fp, "indexed", "added as a file node")
            else:
                # An existing node keeps whatever a person wrote into it. Role
                # and key_functions follow the code only while they still hold
                # the value this indexer last generated.
                auto = conn.execute(
                    "SELECT role, key_functions FROM node_autogen WHERE node_id = ?",
                    (node_id,),
                ).fetchone()
                if auto is not None:
                    if row["role"] == auto["role"]:
                        conn.execute(
                            "UPDATE nodes SET role = ? WHERE id = ?",
                            (node_data["role"], node_id),
                        )
                        conn.execute(
                            "UPDATE node_autogen SET role = ? WHERE node_id = ?",
                            (node_data["role"], node_id),
                        )
                    if row["key_functions"] == auto["key_functions"]:
                        conn.execute(
                            "UPDATE nodes SET key_functions = ? WHERE id = ?",
                            (key_funcs_json, node_id),
                        )
                        conn.execute(
                            "UPDATE node_autogen SET key_functions = ? "
                            "WHERE node_id = ?",
                            (key_funcs_json, node_id),
                        )
                nodes_updated += 1
                _note(fp, "indexed", "re-indexed (content changed)")

            for old in conn.execute(
                "SELECT name FROM symbols WHERE file_node_id = ?", (node_id,)
            ):
                affected_names.add(old["name"])
            conn.execute("DELETE FROM symbols WHERE file_node_id = ?", (node_id,))
            rows = _symbol_rows(fp, symbols)
            conn.executemany(
                f"INSERT OR REPLACE INTO symbols ({_SYMBOL_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            symbols_added += len(rows)
            affected_names.update(r[2] for r in rows)
            processed.append(fp)

        if collect_decisions:
            for fp in current:
                if fp not in hashes and f"file:{fp}" in existing_ids:
                    _note(fp, "skipped", "already in the graph (unchanged)")

        # ---- Call edges ----------------------------------------------------
        # A call resolves by name to the lowest-id symbol of that name, so a
        # name's target can change when ANY file defining it changes. Callers
        # whose ``calls`` mention an affected name are recomputed, wherever
        # they live; callers in re-parsed files always are.
        call_edges_added = _recompute_call_edges(
            conn, {f"file:{fp}" for fp in processed}, affected_names
        )

        # ---- Import edges --------------------------------------------------
        # Resolving an import probes the filesystem, so adding or removing a
        # file can change what ANOTHER file's imports point at. When the set
        # of files changed, every file's imports are re-resolved; when only
        # content changed, just the re-parsed files' are.
        structural = bool(added_paths) or bool(existing_ids - current_ids)
        have_node = {fid[len("file:") :] for fid in existing_ids & current_ids} | set(
            processed
        )
        edge_sources = sorted(have_node) if structural else sorted(processed)
        edges_added = _recompute_import_edges(
            conn, project_root, edge_sources, have_node
        )

        nodes_total = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

    node_count_files = len(current_set)
    return {
        "files_processed": node_count_files,
        "nodes_added": nodes_added,
        "nodes_updated": nodes_updated,
        "nodes_total": nodes_total,
        "nodes_removed": nodes_removed,
        "nodes_skipped": node_count_files - nodes_added,
        "edges_added": edges_added,
        "symbols_added": symbols_added,
        "call_edges_added": call_edges_added,
        "files_added": files_added,
        # What the caller stores AFTER this commit.
        "file_hashes": hashes,
        "removed_paths": removed_paths,
        # Both empty unless collect_decisions=True — see _note.
        "decisions": decisions,
        "excluded_dirs": excluded_dirs,
    }


def _recompute_call_edges(
    conn: sqlite3.Connection, fresh_file_ids: set[str], affected_names: set[str]
) -> int:
    """Re-resolve call edges for fresh symbols and for callers of changed names.

    Returns the number of edges written.
    """
    target_by_name: dict[str, str] = {}
    for row in conn.execute("SELECT name, MIN(id) AS id FROM symbols GROUP BY name"):
        target_by_name[row["name"]] = row["id"]

    callers: list[tuple[str, str, bool]] = []  # id, calls json, is_fresh
    for row in conn.execute(
        "SELECT id, file_node_id, calls FROM symbols "
        "WHERE calls IS NOT NULL AND calls != '[]'"
    ):
        fresh = row["file_node_id"] in fresh_file_ids
        if fresh or any(n in row["calls"] for n in affected_names):
            callers.append((row["id"], row["calls"], fresh))

    stale = [(cid,) for cid, _calls, fresh in callers if not fresh]
    if stale:
        conn.executemany("DELETE FROM call_edges WHERE caller_id = ?", stale)

    new_edges: set[tuple[str, str]] = set()
    for caller_id, calls_json, _fresh in callers:
        try:
            calls = json.loads(calls_json)
        except (json.JSONDecodeError, TypeError):
            continue
        for callee_name in calls:
            callee_id = target_by_name.get(callee_name)
            if callee_id is not None and callee_id != caller_id:
                new_edges.add((caller_id, callee_id))
    conn.executemany(
        "INSERT OR REPLACE INTO call_edges (caller_id, callee_id, line) "
        "VALUES (?, ?, NULL)",
        sorted(new_edges),
    )
    return len(new_edges)


def _recompute_import_edges(
    conn: sqlite3.Connection,
    project_root: str,
    sources: list[str],
    current_set: set[str],
) -> int:
    """Re-derive ``imports`` edges for ``sources`` from their current imports."""
    conn.executemany(
        "DELETE FROM edges WHERE source_id = ?", [(f"file:{fp}",) for fp in sources]
    )
    new_edges: list[tuple[str, str]] = []
    for fp in sources:
        abs_path = os.path.join(project_root, fp)
        if not os.path.exists(abs_path):
            continue
        try:
            imported = extract_imports(abs_path, project_root)
        except Exception:
            continue
        for imp_path in imported:
            if imp_path in current_set:
                new_edges.append((f"file:{fp}", f"file:{imp_path}"))
    conn.executemany(
        "INSERT OR REPLACE INTO edges (source_id, target_id, kind, line) "
        "VALUES (?, ?, 'imports', NULL)",
        new_edges,
    )
    return len(new_edges)


def generate_roadmap_stub(project_root: str, output_path: str):
    if os.path.exists(output_path):
        return

    phase_name = "Phase 1: Initial Development"
    desc = "Bootstrap project and core architecture."

    try:
        out = (
            subprocess.check_output(
                ["git", "-C", project_root, "log", "-1", "--pretty=format:%s"],
                stderr=subprocess.DEVNULL,
            )
            .decode("utf-8")
            .strip()
        )
        if out:
            desc = f"Latest context: {out}"
    except Exception:
        pass

    stub = {
        "project": Path(project_root).name,
        "version": "1.0",
        "current_phase": {
            "number": 1,
            "name": phase_name,
            "status": "in_progress",
            "next_action": "Review architecture and implement core components.",
            "open_changesets": [],
            "description": desc,
            "goal": desc,
        },
        "upcoming_phases": [],
        "deferred": [],
        "completed_phases": [],
    }

    from mcp_server.storage.atomic import atomic_write_text

    atomic_write_text(
        Path(output_path),
        yaml.safe_dump(
            stub, default_flow_style=False, sort_keys=False, allow_unicode=True
        ),
    )
    print(f"Created initial roadmap: {output_path}")
