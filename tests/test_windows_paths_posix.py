"""Project-relative paths are stored and compared with forward slashes.

Git reports ``src/a.py``; Windows ``str(path)`` gives ``src\\a.py``. When the
two forms mix, an agent asking about ``src/a.py`` misses the graph row, the
fix history and the locked decision recorded under the other spelling.

These tests pass trivially on macOS/Linux except where they feed backslash
input, which only means something on Windows.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

import mcp_server.paths as paths
from indexer import fix_history
from indexer.index_codebase import cmd_incremental
from indexer.sqlite_graph import SQLiteGraph
from mcp_server.engine.events import EventType, HookEvent
from mcp_server.engine.policies.decision_lock import DecisionLock
from mcp_server.engine.signals import SignalContext
from mcp_server.storage import decisions_store
from mcp_server.tools import graph

windows_only = pytest.mark.skipif(
    sys.platform != "win32",
    reason="a backslash is part of a file name on POSIX, not a separator",
)


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    root = (tmp_path / "proj").resolve()
    (root / ".codevira").mkdir(parents=True)
    (root / ".codevira" / "config.yaml").write_text(
        "project:\n  name: posix\n  watched_dirs: [src]\n  file_extensions: ['.py']\n",
        encoding="utf-8",
    )
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "pkg" / "b.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8"
    )
    (root / "src" / "pkg" / "a.py").write_text(
        "from src.pkg.b import helper\n\n\ndef run():\n    return helper()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(paths, "_project_dir_override", None)
    monkeypatch.chdir(root)
    return root


def _graph_db() -> SQLiteGraph:
    return SQLiteGraph(graph._graph_dir() / "graph.db")


def _stored_paths() -> set[str]:
    db = _graph_db()
    try:
        nodes = {
            r["file_path"]
            for r in db.conn.execute("SELECT file_path FROM nodes WHERE kind='file'")
        }
        return nodes | set(db.get_all_file_hashes())
    finally:
        db.close()


def test_index_stores_forward_slashes(project):
    cmd_incremental(quiet=True)

    stored = _stored_paths()
    assert "src/pkg/a.py" in stored
    assert not [p for p in stored if "\\" in p]


@windows_only
def test_get_impact_accepts_either_separator(project):
    cmd_incremental(quiet=True)

    forward = graph.get_impact("src/pkg/b.py")
    backward = graph.get_impact("src\\pkg\\b.py")

    assert forward["blast_radius"] >= 1
    assert backward["blast_radius"] == forward["blast_radius"]
    assert backward["target_file"] == "src/pkg/b.py"


@windows_only
def test_get_node_accepts_either_separator(project):
    cmd_incremental(quiet=True)

    node = graph.get_node("src\\pkg\\b.py")

    assert node["found"] is True
    assert node["file_path"] == "src/pkg/b.py"


@windows_only
def test_old_backslash_rows_are_rebuilt_by_next_index(project):
    cmd_incremental(quiet=True)
    db = _graph_db()
    db.add_node(
        "file:src\\pkg\\a.py", "file", "a.py", "src\\pkg\\a.py", role="old", layer="x"
    )
    db.update_file_hash("src\\pkg\\a.py", "0" * 64)
    db.close()

    cmd_incremental(quiet=True)

    assert not [p for p in _stored_paths() if "\\" in p]
    assert "src/pkg/a.py" in _stored_paths()


@windows_only
def test_record_decision_stores_forward_slashes(project):
    decision_id = decisions_store.record("keep helper pure", file_path="src\\pkg\\b.py")

    found = decisions_store.list_all(file_pattern="src/pkg/b.py")["decisions"]

    assert [d["id"] for d in found] == [decision_id]
    assert found[0]["file_path"] == "src/pkg/b.py"


def _locked_edit(root: Path, target: Path):
    event = HookEvent(
        event_type=EventType.PRE_TOOL_USE,
        project_root=root,
        tool_name="Write",
        target_file=target,
        proposed_diff="def run():\n    return 2\n",
    )
    return DecisionLock().evaluate(event, SignalContext(project_root=root))


@windows_only
@pytest.mark.parametrize(
    "stored",
    ["src\\pkg\\a.py", "src\\[slug]\\page.py", "src/[slug]/page.py"],
)
def test_lock_blocks_whichever_way_the_path_was_stored(project, stored):
    """Records written before this fix keep their backslashes on disk. The
    bracket cases matter: fnmatch reads ``[slug]`` as a pattern, so only a
    separator-blind exact match finds them."""
    target = project / Path(stored.replace("\\", "/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def run():\n    return 1\n", encoding="utf-8")
    decisions_store.record("do not change run()", do_not_revert=True)
    log = project / ".codevira" / "decisions.jsonl"
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    rows[-1]["file_path"] = stored
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    verdict = _locked_edit(project, target)

    assert verdict.action == "block"


@windows_only
def test_fix_history_lookup_matches_git_spelling(project):
    fix_history.record_fix(project, "src/pkg/b.py", 1, 2, "fixed helper")

    by_path = fix_history.lookup(project, project / "src" / "pkg" / "b.py")
    by_backslash = fix_history.lookup(project, "src\\pkg\\b.py")

    assert [f["description"] for f in by_path] == ["fixed helper"]
    assert by_backslash == by_path


@pytest.mark.skipif(os.name != "nt", reason="Windows paths use backslashes")
@pytest.mark.parametrize(
    "path",
    [
        r"C:\Users\a\proj\.claude\worktrees\fix-1",
        os.path.join(tempfile.gettempdir(), "scratch", "proj"),
    ],
)
def test_register_all_skips_worktrees_and_temp_folders(path):
    from mcp_server.register_all import _is_junk

    assert _is_junk(path + "/")


@pytest.mark.skipif(os.name != "nt", reason="Windows paths use backslashes")
def test_register_all_keeps_a_real_windows_project():
    from mcp_server.register_all import _is_junk

    assert not _is_junk(r"C:\Users\a\Documents\temp-sensor" + "/")
