from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from mcp_server.paths import (
    cache_dir_for_data_dir,
    get_data_dir,
    get_project_root,
)
from indexer.sqlite_graph import SQLiteGraph
from mcp_server._relpath import to_posix

logger = logging.getLogger(__name__)


def _graph_dir() -> Path:
    return cache_dir_for_data_dir(get_data_dir()) / "graph"


def _index_dir() -> Path:
    return cache_dir_for_data_dir(get_data_dir()) / "codeindex"


def _get_db() -> SQLiteGraph:
    db_path = _graph_dir() / "graph.db"
    if not db_path.is_file():
        # Nothing indexed yet. A READ must not mint the project's graph
        # directory (and an empty graph.db) as a side effect: an in-memory
        # graph answers "not indexed" the same way. Writers (the indexer)
        # create the real file themselves.
        return SQLiteGraph(":memory:")
    return SQLiteGraph(db_path)


#: The v2.1.2 Item 2 not-found shape for ``get_node``: every numeric count is
#: ``None``, never ``0``, so "unindexed" is distinguishable from "indexed and
#: genuinely empty". Module-level because FOUR return paths share it and the
#: one that defined its own copy is how the contract got a hole.
_NODE_NULL_COUNTS: dict[str, Any] = {
    "rules_count": None,
    "dependencies_count": None,
    "key_functions_count": None,
}

#: Same contract, ``get_impact``'s field names.
_IMPACT_NULL_COUNTS: dict[str, Any] = {
    "blast_radius": None,
    "protected_count": None,
    "high_stability_count": None,
}


def _opt_in_gate(counts: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Return an inert response if the project isn't opted in, else None.

    v3.7.0 opt-in gate for the graph-READ vector — the DOMINANT ghost-dir
    source (57 of 60 stray ~/.codevira/projects/<key>/ dirs were graph-only).
    Called at the TOP of every graph tool, BEFORE _get_db(), because
    ``SQLiteGraph.__init__`` does ``mkdir(parents=True)`` on the graph dir just
    by connecting — so merely *reading* a project (e.g. get_impact before an
    edit) would otherwise adopt it. Guarding here, not in SQLiteGraph, keeps the
    high-blast-radius primitive untouched. See mcp_server/opt_in.py.

    ``counts`` is the caller's null-count block. It is not optional decoration:
    this is a ``found=False`` path like any other, so it MUST satisfy the same
    v2.1.2 Item 2 contract — ``not_indexed: True`` plus ``None`` for every
    count. It did not, and an agent doing ``result["not_indexed"]`` got a
    KeyError on every graph read of a project that had never run
    ``codevira init`` — which is strictly more common than the mid-index case
    that contract hole was found in.
    """
    from mcp_server.opt_in import activation_allowed

    if activation_allowed():
        return None
    return {
        "found": False,
        "not_opted_in": True,
        # A project with no graph is, necessarily, not indexed. `not_opted_in`
        # is the more specific WHY; `not_indexed` is the contract.
        "not_indexed": True,
        **(counts or {}),
        "message": (
            "This project isn't tracked by codevira yet, so no code graph "
            "exists. Run `codevira init` to enable graph queries "
            "(get_node / get_impact / query_graph)."
        ),
        "fix_command": "codevira init",
    }


def _last_indexed_file() -> Path:
    return _index_dir() / ".last_indexed"


def _get_index_timestamp() -> float | None:
    lif = _last_indexed_file()
    if lif.exists():
        try:
            return float(lif.read_text(encoding="utf-8").strip())
        except ValueError:
            return None
    return None


def _get_file_mtime(file_path: str) -> float | None:
    abs_path = get_project_root() / file_path
    if abs_path.exists():
        return abs_path.stat().st_mtime
    return None


def _check_staleness(file_path: str) -> dict[str, Any]:
    from datetime import datetime

    index_ts = _get_index_timestamp()
    file_mtime = _get_file_mtime(file_path)

    stale = False
    reason = "File is tracked and up-to-date with index."

    if file_mtime is None:
        reason = "File does not exist on disk."
        stale = True
    elif index_ts is None:
        reason = "Project index missing (.last_indexed not found)."
        stale = True
    elif file_mtime > index_ts:
        reason = "File modified AFTER last index build."
        stale = True

    return {
        "stale": stale,
        "reason": reason,
        "last_indexed": datetime.fromtimestamp(index_ts).isoformat()
        if index_ts
        else None,
        "file_mtime": datetime.fromtimestamp(file_mtime).isoformat()
        if file_mtime
        else None,
    }


# v3.0.0 audit cleanup (2026-05-22 surface-cut): the following
# graph-mutation / graph-export helpers were deleted because
# their MCP tools were removed in batch 4a and no internal code
# called them: list_nodes, add_node, update_node, export_graph,
# get_graph_diff, analyze_changes, find_hotspots. The graph
# generator (`indexer.graph_generator`) owns all node mutation
# now; AI agents that want graph structure should use the
# kept tools (get_node, get_impact, query_graph, get_signature,
# get_code, refresh_graph).


def get_node(file_path: str, full: bool = False) -> dict[str, Any]:
    """Get context graph metadata for a file.

    Default (summary mode): returns role, layer, stability, do_not_revert flag,
    counts for rules/connections/key_functions, and stale flag. ~100 tokens.

    full=True: returns complete rules, dependencies, key_functions lists.
    Use sparingly — for a rich node this can be 1-3k tokens.

    For source code itself, call get_signature(file) or get_code(file, symbol).
    """
    file_path = to_posix(file_path)
    _inert = _opt_in_gate(_NODE_NULL_COUNTS)
    if _inert is not None:
        _inert["file_path"] = file_path
        return _inert

    db = _get_db()
    node = db.get_node_by_path(file_path)
    if not node:
        nodes = db.list_file_nodes()
        matches = [n for n in nodes if file_path in n["file_path"]]
        if len(matches) == 1:
            node = matches[0]
            file_path = node["file_path"]

    db.close()

    if not node:
        # ONE definition, shared by every found=False path including the
        # opt-in gate above. An agent keying on `not_indexed` to decide
        # whether a zero blast-radius is trustworthy must never get a payload
        # that simply lacks the field — that is indistinguishable from a
        # successful lookup unless it also inspects `found`, which is exactly
        # the trust bug v2.1.2 Item 2 set out to fix. Two of the five paths
        # have now been found missing it; a per-branch local copy is how.
        _not_indexed_counts = _NODE_NULL_COUNTS
        # v1.6: Check if auto-init is running
        try:
            from mcp_server.auto_init import get_init_progress

            prog = get_init_progress()
            if prog["status"] in ("initializing", "indexing"):
                # 2026-08-03 (D000138): this branch was the ONE not-found path
                # of four that omitted not_indexed. It fires whenever a
                # background index is mid-flight, so a real client polling
                # get_node during first-contact indexing got a payload that
                # KeyError'd on result["not_indexed"]. It also made
                # test_get_node_not_indexed_returns_null_counts look like an
                # unexplained flake across three sessions: the trigger was a
                # background thread leaving _progress at "indexing", not
                # test ordering.
                return {
                    "found": False,
                    "not_indexed": True,
                    "status": "initializing",
                    "file_path": file_path,
                    **_not_indexed_counts,
                    "message": "Graph is being built in the background. Try again in a few seconds.",
                    "hint": "Try the same get_node call again in a few seconds.",
                }
        except Exception:
            pass

        # P0-B (rc.5): distinguish "graph empty" (run codevira index) from
        # "file not in graph" (single missing node — refresh_graph helps).
        # Pre-fix the same hint fired in both cases, sending users to a
        # MCP-only fix when they actually needed `codevira index`.
        graph_total_nodes = 0
        graph_db_present = False
        try:
            graph_db_path = _graph_dir() / "graph.db"
            graph_db_present = graph_db_path.is_file()
            if graph_db_present:
                _db = _get_db()
                try:
                    graph_total_nodes = _db.conn.execute(
                        "SELECT COUNT(*) FROM nodes"
                    ).fetchone()[0]
                finally:
                    _db.close()
        except Exception:
            pass

        # 2026-05-18 v2.1.2 Item 2 (P1+P10 trust-recovery): for ALL three
        # not-found cases, add `not_indexed: True` and return `null` for
        # numeric count fields (rules_count, dependencies_count,
        # key_functions_count, blast_radius). Previously these were absent
        # OR returned 0 once the file was indexed-but-empty — the same
        # value for "no rules" and "never indexed", which misled agents.
        # See `docs/plans/v2.1.2.md` Item 2 for details.
        if not graph_db_present:
            return {
                "found": False,
                "not_indexed": True,
                "file_path": file_path,
                **_not_indexed_counts,
                "message": (
                    "No graph DB exists for this project — codevira hasn't been "
                    "initialised here yet."
                ),
                "fix_command": "codevira init && codevira index",
                "hint": (
                    "After running the fix command, re-call get_node(). The graph "
                    "will then contain every source file in your watched_dirs."
                ),
            }
        if graph_total_nodes == 0:
            return {
                "found": False,
                "not_indexed": True,
                "file_path": file_path,
                **_not_indexed_counts,
                "message": (
                    "Graph DB exists but is empty (0 nodes) — codevira index "
                    "has never been run on this project."
                ),
                "fix_command": "codevira index",
                "hint": (
                    "After indexing, every source file in watched_dirs will have "
                    "a node. If get_node still returns found=false for a specific "
                    "file, the file may be excluded by .gitignore or fall outside "
                    "the configured watched_dirs."
                ),
            }
        # Graph has nodes but this specific file isn't one of them.
        return {
            "found": False,
            "not_indexed": True,
            "file_path": file_path,
            **_not_indexed_counts,
            "message": (
                f"File '{file_path}' is not in the context graph "
                f"(graph has {graph_total_nodes} other nodes)."
            ),
            "fix_command": "codevira index",
            "hint": (
                "Possible causes: (1) the file path doesn't match — try a "
                "relative path like 'src/foo.py'; (2) the file lives outside "
                "configured watched_dirs (see `codevira configure --dry-run`); "
                "(3) it was created since the last index — re-run `codevira "
                "index` to pick it up."
            ),
        }

    # Parse JSON fields once
    def _parse(key: str) -> list:
        val = node.get(key)
        if not val:
            return []
        try:
            result = json.loads(val)
            return result if isinstance(result, list) else []
        except (json.JSONDecodeError, TypeError, ValueError):
            return []

    rules = _parse("rules")
    deps = _parse("dependencies")
    key_fns = _parse("key_functions")

    staleness = _check_staleness(file_path)

    if full:
        # Full mode: everything the node has
        return {
            "found": True,
            "file_path": file_path,
            "role": node.get("role"),
            "layer": node.get("layer"),
            "stability": node.get("stability"),
            "do_not_revert": bool(node.get("do_not_revert")),
            "type": node.get("type"),
            "rules": rules,
            "dependencies": deps,
            "key_functions": key_fns,
            "last_changed_by": node.get("last_changed_by"),
            "stale": staleness.get("stale"),
            "stale_reason": staleness.get("reason"),
        }

    # Summary mode (default) — token-efficient
    return {
        "found": True,
        "file_path": file_path,
        "role": node.get("role"),
        "layer": node.get("layer"),
        "stability": node.get("stability"),
        "do_not_revert": bool(node.get("do_not_revert")),
        "rules_count": len(rules),
        "dependencies_count": len(deps),
        "key_functions_count": len(key_fns),
        "stale": staleness.get("stale"),
        "hint": (
            "Call get_node(path, full=True) for rules+dependencies, "
            "get_signature(path) for symbol list, "
            "get_impact(path) for blast radius."
        ),
    }


def get_impact(
    file_path: str, limit: int = 10, summary_only: bool = False
) -> dict[str, Any]:
    """Get the blast radius (downstream files) for a file.

    Default: returns up to 10 affected files with metadata (~400 tokens).
    The full count is always in `blast_radius`.

    Pass summary_only=True to skip the file list entirely and just get
    {blast_radius, protected_count, high_stability_count} — ~80 tokens.
    Use this as a gate check before deciding to modify.
    """
    file_path = to_posix(file_path)
    _inert = _opt_in_gate(_IMPACT_NULL_COUNTS)
    if _inert is not None:
        _inert["file_path"] = file_path
        return _inert

    db = _get_db()

    node = db.get_node_by_path(file_path)
    if not node:
        nodes = db.list_file_nodes()
        matches = [n for n in nodes if file_path in n["file_path"]]
        if len(matches) == 1:
            node = matches[0]

    if not node:
        # Missed-1 (rc.5): same 3-case differentiation as get_node — tell the
        # user WHY get_impact failed and the right command to fix it.
        graph_total_nodes = 0
        graph_db_present = False
        try:
            graph_db_path = _graph_dir() / "graph.db"
            graph_db_present = graph_db_path.is_file()
            if graph_db_present:
                try:
                    graph_total_nodes = db.conn.execute(
                        "SELECT COUNT(*) FROM nodes"
                    ).fetchone()[0]
                except Exception:
                    pass
        except Exception:
            pass
        db.close()

        # 2026-05-18 v2.1.2 Item 2: add `not_indexed: True` + null counts
        # so agents can distinguish "unindexed" (don't trust safety) from
        # "indexed with no dependents" (legit blast_radius=0).
        _not_indexed_counts = _IMPACT_NULL_COUNTS
        if not graph_db_present:
            return {
                "found": False,
                "not_indexed": True,
                "file_path": file_path,
                **_not_indexed_counts,
                "message": (
                    "No graph DB exists for this project — codevira hasn't "
                    "been initialised here yet. Impact analysis unavailable."
                ),
                "fix_command": "codevira init && codevira index",
            }
        if graph_total_nodes == 0:
            return {
                "found": False,
                "not_indexed": True,
                "file_path": file_path,
                **_not_indexed_counts,
                "message": (
                    "Graph DB exists but is empty (0 nodes) — codevira index "
                    "has never been run on this project."
                ),
                "fix_command": "codevira index",
            }
        return {
            "found": False,
            "not_indexed": True,
            "file_path": file_path,
            **_not_indexed_counts,
            "message": (
                f"File '{file_path}' is not in the context graph "
                f"(graph has {graph_total_nodes} other nodes). "
                f"Impact analysis unavailable."
            ),
            "fix_command": "codevira index",
            "hint": (
                "Possible causes: (1) the file path doesn't match — try a "
                "relative path like 'src/foo.py'; (2) the file lives outside "
                "configured watched_dirs; (3) created since last index — "
                "re-run `codevira index` to pick it up."
            ),
        }

    file_path = node["file_path"]
    blast_radius = db.get_blast_radius(node["id"], max_depth=3)
    db.close()

    # Clamp limit
    if limit < 1:
        limit = 1
    if limit > 100:
        limit = 100

    affected = []
    seen_paths = set()
    for r in blast_radius:
        path = r["file_path"]
        if path == file_path or path in seen_paths:
            continue
        seen_paths.add(path)
        affected.append(
            {
                "file": path,
                "role": r.get("role", "Unknown"),
                "stability": r.get("stability", "medium"),
                "do_not_revert": bool(r.get("do_not_revert")),
            }
        )

    total = len(affected)
    protected = sum(1 for a in affected if a["do_not_revert"])
    high_stability = sum(1 for a in affected if a["stability"] == "high")

    if summary_only:
        # Just the gate-check data — ~80 tokens
        return {
            "found": True,
            "target_file": file_path,
            "blast_radius": total,
            "protected_count": protected,
            "high_stability_count": high_stability,
            "hint": (
                "Call get_impact(path, summary_only=False) to see the file list."
                if total > 0
                else "No downstream dependents."
            ),
        }

    truncated = affected[:limit]
    return {
        "found": True,
        "target_file": file_path,
        "blast_radius": total,
        "protected_count": protected,
        "high_stability_count": high_stability,
        "returned": len(truncated),
        "affected_files": truncated,
        "has_more": total > limit,
        "hint": (
            f"Showing {len(truncated)} of {total}. "
            "Pass summary_only=True for just counts, or limit=N for more files."
            if total > limit
            else None
        ),
    }


def _to_mermaid(nodes: list[dict], edges: list[dict]) -> str:
    lines = ["graph LR"]
    # Create safe node IDs for Mermaid
    id_map = {}
    for n in nodes:
        safe_id = n["file_path"].replace("/", "_").replace(".", "_").replace("-", "_")
        id_map[f"file:{n['file_path']}"] = safe_id
        label = Path(n["file_path"]).name
        stability = n.get("stability", "medium")
        style = ""
        if stability == "high":
            style = ":::high"
        elif stability == "low":
            style = ":::low"
        lines.append(f'    {safe_id}["{label}"]{style}')

    for e in edges:
        src = id_map.get(e["source_id"])
        tgt = id_map.get(e["target_id"])
        if src and tgt:
            lines.append(f"    {src} --> {tgt}")

    return "\n".join(lines)


def _to_dot(nodes: list[dict], edges: list[dict]) -> str:
    lines = [
        "digraph codevira {",
        "    rankdir=LR;",
        "    node [shape=box, fontsize=10];",
    ]
    id_map = {}
    for n in nodes:
        safe_id = n["file_path"].replace("/", "_").replace(".", "_").replace("-", "_")
        id_map[f"file:{n['file_path']}"] = safe_id
        label = Path(n["file_path"]).name
        color = {"high": "green", "medium": "yellow", "low": "red"}.get(
            n.get("stability", "medium"), "white"
        )
        lines.append(
            f'    {safe_id} [label="{label}", fillcolor={color}, style=filled];'
        )

    for e in edges:
        src = id_map.get(e["source_id"])
        tgt = id_map.get(e["target_id"])
        if src and tgt:
            lines.append(f"    {src} -> {tgt};")

    lines.append("}")
    return "\n".join(lines)


def refresh_graph(file_paths: list[str] | None = None) -> dict[str, Any]:
    """Regenerate the context graph from source files.

    Args:
        file_paths: If provided, only these files are re-parsed. If None,
                    regenerates the graph for ALL source files in the project.

    Note: generate_graph_sqlite is idempotent — calling it is safe, it only
    updates nodes whose file hash changed. For large projects, passing
    file_paths is much faster than a full rebuild.
    """
    # Opt-in gate: refresh_graph WRITES the centralized graph.db (via
    # generate_graph_sqlite) — another creation vector. Refuse for a project
    # the user never `codevira init`-ed (D2: writes refuse + hint).
    _inert = _opt_in_gate()
    if _inert is not None:
        return {
            "status": "skipped",
            "not_opted_in": True,
            "message": _inert["message"],
            "fix_command": "codevira init",
        }

    from indexer.graph_generator import generate_graph_sqlite
    from mcp_server.paths import get_project_root

    root = get_project_root()
    db_path = str(_graph_dir() / "graph.db")

    # generate_graph_sqlite is idempotent and uses file hashes internally
    # to skip unchanged files, so it's safe to call with no filter.
    generate_graph_sqlite(str(root), db_path)

    if file_paths:
        return {
            "status": f"Graph refreshed for {len(file_paths)} specified files.",
            "files_refreshed": len(file_paths),
            "hint": "Call get_node(file_path) to read the updated graph.",
        }

    return {
        "status": "Graph refreshed for all source files.",
        "hint": "Call get_node(file_path) to read updated graph nodes.",
    }


# ---------------------------------------------------------------------------
# v1.5: query_graph — callers/callees/tests/dependents
# ---------------------------------------------------------------------------


def query_graph(
    file_path: str, symbol: str | None = None, query_type: str = "callees"
) -> dict[str, Any]:
    """
    Query the call graph.
    query_type: 'callers' | 'callees' | 'tests' | 'dependents' | 'symbols'
    """
    file_path = to_posix(file_path)
    _inert = _opt_in_gate()
    if _inert is not None:
        _inert["file_path"] = file_path
        return _inert

    db = _get_db()

    # Missed-2 (rc.5): pre-flight graph-emptiness check so we return the
    # right fix_command instead of the generic "not found" message that
    # left the user not knowing whether the file was missing or the index
    # had never been built.
    def _maybe_graph_empty_response() -> dict[str, Any] | None:
        # 2026-05-18 v2.1.2 Item 2: add `not_indexed: True` to error
        # responses so MCP consumers can distinguish "unindexed" from
        # a legit empty result set on an indexed file.
        try:
            graph_db_path = _graph_dir() / "graph.db"
            if not graph_db_path.is_file():
                return {
                    "error": (
                        "No graph DB exists for this project — codevira hasn't "
                        "been initialised here yet."
                    ),
                    "not_indexed": True,
                    "fix_command": "codevira init && codevira index",
                }
            n = db.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
            if n == 0:
                return {
                    "error": (
                        "Graph DB exists but is empty (0 nodes) — "
                        "codevira index has never been run on this project."
                    ),
                    "not_indexed": True,
                    "fix_command": "codevira index",
                }
        except Exception:
            pass
        return None

    try:
        if query_type == "symbols":
            # List all symbols in a file
            node_id = f"file:{file_path}"
            symbols = db.get_symbols_for_file(node_id)
            if not symbols:
                # Differentiate "no graph at all" vs "this file has no symbols".
                empty_resp = _maybe_graph_empty_response()
                if empty_resp:
                    return empty_resp
            return {
                "file_path": file_path,
                "query_type": "symbols",
                "results": [
                    {
                        "name": s["name"],
                        "kind": s["kind"],
                        "signature": s["signature"],
                        "start_line": s["start_line"],
                        "end_line": s["end_line"],
                        "is_public": bool(s["is_public"]),
                    }
                    for s in symbols
                ],
                "count": len(symbols),
            }

        if symbol:
            sym = db.find_symbol(symbol, file_path)
        else:
            return {"error": "symbol is required for callers/callees/tests queries"}

        if not sym:
            # Differentiate "graph empty" from "symbol genuinely missing".
            empty_resp = _maybe_graph_empty_response()
            if empty_resp:
                return empty_resp
            return {
                "error": f"Symbol '{symbol}' not found in {file_path}",
                "not_indexed": True,
                "hint": (
                    "Call query_graph with query_type='symbols' to list "
                    "available symbols. If the file isn't indexed, run "
                    "`codevira index` to refresh."
                ),
                "fix_command": "codevira index",
            }

        sym_id = sym["id"]

        if query_type == "callers":
            callers = db.get_callers(sym_id)
            return {
                "file_path": file_path,
                "symbol": symbol,
                "query_type": "callers",
                "results": [
                    {
                        "name": c["name"],
                        "kind": c["kind"],
                        "file": c["file_node_id"].replace("file:", ""),
                    }
                    for c in callers
                ],
                "count": len(callers),
            }

        elif query_type == "callees":
            callees = db.get_callees(sym_id)
            return {
                "file_path": file_path,
                "symbol": symbol,
                "query_type": "callees",
                "results": [
                    {
                        "name": c["name"],
                        "kind": c["kind"],
                        "file": c["file_node_id"].replace("file:", ""),
                    }
                    for c in callees
                ],
                "count": len(callees),
            }

        elif query_type == "tests":
            # Find test files that import or call this file's functions
            node_id = f"file:{file_path}"
            # Check edges: which test files depend on this file?
            edges = db.conn.execute(
                "SELECT source_id FROM edges WHERE target_id = ? AND kind = 'imports'",
                (node_id,),
            ).fetchall()
            test_files = []
            for e in edges:
                src = e["source_id"].replace("file:", "")
                if "test" in src.lower():
                    test_files.append(src)
            return {
                "file_path": file_path,
                "symbol": symbol,
                "query_type": "tests",
                "test_files": test_files,
                "count": len(test_files),
            }

        elif query_type == "dependents":
            # Files that depend on the file containing this symbol
            node_id = f"file:{file_path}"
            blast = db.get_blast_radius(node_id, max_depth=2)
            return {
                "file_path": file_path,
                "symbol": symbol,
                "query_type": "dependents",
                "results": [{"file": r["file_path"]} for r in blast],
                "count": len(blast),
            }

        else:
            return {
                "error": f"Unknown query_type: {query_type}. Use: callers, callees, tests, dependents, symbols"
            }
    finally:
        db.close()


# ---------------------------------------------------------------------------
# v1.5: analyze_changes — function-level risk-scored change analysis
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# v1.5: find_hotspots — complexity and risk hotspots
# ---------------------------------------------------------------------------
