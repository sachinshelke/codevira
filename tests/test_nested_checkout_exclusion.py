"""Worktrees and nested checkouts are not part of the project.

``.claude/worktrees/*``, ``.worktrees/*`` and any sub-directory with its own
``.git`` (a file for a linked worktree, a directory for a clone or submodule)
must be pruned by EVERY walker that enumerates project source, because they
hold copies of the same code. On one real project 92% of the index was
worktree copies.

One shared matcher (``indexer.exclusions``) owns the rule; each walker below
is tested separately because the failure being guarded is "one walker kept its
own list and missed it".
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from indexer import exclusions
from indexer.graph_generator import generate_graph_sqlite, walk_source_files
from indexer.sqlite_graph import SQLiteGraph


def _write(path: Path, text: str = "def f():\n    return 1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _make_project(root: Path) -> Path:
    """A project with real source plus every kind of excluded copy."""
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir()  # the root's own .git is the root, not an exclusion
    _write(root / "src" / "app.py")
    _write(root / "src" / "util.py")
    # Claude Code worktree (has a .git FILE).
    _write(root / ".claude" / "worktrees" / "agent-1" / "src" / "app.py")
    (root / ".claude" / "worktrees" / "agent-1" / ".git").write_text("gitdir: x\n")
    # A worktree under .worktrees (with NO .git entry: the name alone excludes).
    _write(root / ".worktrees" / "feat" / "src" / "app.py")
    # Nested clone (.git DIRECTORY) at an ordinary path.
    _write(root / "vendored_clone" / "lib.py")
    (root / "vendored_clone" / ".git").mkdir()
    # Nested linked worktree (.git FILE) at an ordinary path, deeper.
    _write(root / "src" / "deep" / "sibling" / "x.py")
    (root / "src" / "deep" / "sibling" / ".git").write_text("gitdir: y\n")
    return root


EXPECTED = {"src/app.py", "src/util.py"}


# --------------------------------------------------------------- the matcher


class TestSharedMatcher:
    def test_root_own_git_entry_is_not_an_exclusion(self, tmp_path):
        root = _make_project(tmp_path / "p")
        assert not exclusions.is_nested_checkout(root, root)
        assert not exclusions.is_excluded_path(root, root / "src" / "app.py")

    def test_root_that_is_itself_a_worktree_still_indexes(self, tmp_path):
        root = tmp_path / "wt"
        _write(root / "a.py")
        (root / ".git").write_text("gitdir: /elsewhere\n")  # a worktree root
        assert walk_source_files(str(root), [".py"]) == ["a.py"]

    @pytest.mark.parametrize(
        "rel",
        [
            ".claude/worktrees",
            ".claude/worktrees/agent-1/src/app.py",
            ".worktrees",
            ".worktrees/feat/src/app.py",
            "vendored_clone/lib.py",
            "src/deep/sibling/x.py",
        ],
    )
    def test_excluded_paths(self, tmp_path, rel):
        root = _make_project(tmp_path / "p")
        assert exclusions.is_excluded_path(root, root / rel)

    @pytest.mark.parametrize("rel", ["src/app.py", "src", ".claude/settings.json"])
    def test_ordinary_paths_are_kept(self, tmp_path, rel):
        root = _make_project(tmp_path / "p")
        assert not exclusions.is_excluded_path(root, root / rel)

    def test_a_deleted_file_in_a_worktree_is_still_excluded(self, tmp_path):
        """The watcher sees delete events for paths that no longer exist."""
        root = _make_project(tmp_path / "p")
        gone = root / ".claude" / "worktrees" / "agent-1" / "src" / "gone.py"
        assert exclusions.is_excluded_path(root, gone)

    def test_walk_prunes_instead_of_descending(self, tmp_path):
        root = _make_project(tmp_path / "p")
        seen = [d for d, _, _ in exclusions.walk_project(root)]
        assert not any("worktrees" in d or "vendored_clone" in d for d in seen)
        assert not any(d.endswith("sibling") for d in seen)

    def test_name_skips_still_apply(self, tmp_path):
        root = _make_project(tmp_path / "p")
        _write(root / "node_modules" / "x" / "i.py")
        seen = [d for d, _, _ in exclusions.walk_project(root, {"node_modules"})]
        assert not any("node_modules" in d for d in seen)


# ------------------------------------------------------- each walker, alone


class TestGraphGeneratorWalker:
    def test_walk_source_files(self, tmp_path):
        root = _make_project(tmp_path / "p")
        assert set(walk_source_files(str(root), [".py"])) == EXPECTED

    def test_full_build_never_indexes_them(self, tmp_path):
        root = _make_project(tmp_path / "p")
        db_path = str(tmp_path / "g.db")
        generate_graph_sqlite(str(root), db_path, full=True)
        db = SQLiteGraph(db_path)
        paths = {n["file_path"] for n in db.list_file_nodes()}
        db.close()
        assert paths == EXPECTED

    def test_verbose_counts_files_in_pruned_dirs(self, tmp_path):
        root = _make_project(tmp_path / "p")
        res = generate_graph_sqlite(
            str(root), str(tmp_path / "g.db"), full=True, collect_decisions=True
        )
        assert res["excluded_dirs"]["nested checkout"] >= 3


@pytest.fixture
def indexed_project(project_env):
    project, data_dir, db = project_env
    (data_dir / "config.yaml").write_text(
        "project:\n  name: t\n  watched_dirs:\n    - .\n  file_extensions:\n"
        "    - .py\n  skip_dirs:\n    - node_modules\n"
    )
    _make_project(project)
    return project, data_dir, db


class TestIncrementalIndexWalkers:
    def test_get_changed_files_prunes_them(self, indexed_project):
        from indexer.index_codebase import _get_changed_files

        _project, _data, db = indexed_project
        changed = {p for p, _ in _get_changed_files(db)}
        assert changed == EXPECTED

    def test_requested_files_refuse_them(self, indexed_project):
        from indexer.index_codebase import _get_requested_files

        project, _data, _db = indexed_project
        asked = [
            "src/app.py",
            ".claude/worktrees/agent-1/src/app.py",
            ".worktrees/feat/src/app.py",
            "vendored_clone/lib.py",
            "src/deep/sibling/x.py",
        ]
        assert {p for p, _ in _get_requested_files(asked)} == {"src/app.py"}

    def test_any_files_match_fallback_walker(self, indexed_project):
        """The rglob replacement: only excluded copies exist, so no match."""
        from indexer import index_codebase as ic

        project, _data, _db = indexed_project
        for victim in ("src/app.py", "src/util.py"):
            (project / victim).unlink()
        with patch(
            "mcp_server.gitignore.discover_source_files", side_effect=RuntimeError
        ):
            assert not ic._any_files_match(["."], [".py"], [])
        _write(project / "src" / "back.py")
        with patch(
            "mcp_server.gitignore.discover_source_files", side_effect=RuntimeError
        ):
            assert ic._any_files_match(["."], [".py"], [])

    def test_watcher_ignores_events_in_them(self, indexed_project):
        from indexer import index_codebase as ic

        project, _data, _db = indexed_project
        requests = []
        coalescer = MagicMock()
        coalescer.request.side_effect = lambda: requests.append(1)
        observer = MagicMock()
        config = {
            "watched_dirs": ["."],
            "file_extensions": [".py"],
            "skip_dirs": ["__pycache__"],
        }
        with (
            patch("indexer.index_codebase._load_config", return_value=config),
            patch("indexer.index_codebase.get_project_root", return_value=project),
            patch("indexer.index_codebase.ReindexCoalescer", return_value=coalescer),
            patch("watchdog.observers.Observer", return_value=observer),
        ):
            ic.start_background_watcher(quiet=True)
        handler = observer.schedule.call_args[0][0]

        def fire(rel):
            ev = MagicMock(is_directory=False, src_path=str(project / rel))
            handler.on_modified(ev)

        for rel in (
            ".claude/worktrees/agent-1/src/app.py",
            ".worktrees/feat/src/app.py",
            "vendored_clone/lib.py",
            "src/deep/sibling/x.py",
        ):
            fire(rel)
        assert requests == []
        fire("src/app.py")
        assert requests == [1]


class TestDiscoveryWalkers:
    def test_discover_source_files(self, tmp_path):
        from mcp_server.gitignore import discover_source_files

        root = _make_project(tmp_path / "p")
        found = {p.relative_to(root).as_posix() for p in discover_source_files(root)}
        assert found == EXPECTED

    def test_nested_checkout_gitignore_is_not_merged(self, tmp_path):
        """Its ignore rules describe ITS tree, not ours."""
        from mcp_server.gitignore import discover_source_files, load_gitignore_spec

        root = _make_project(tmp_path / "p")
        (root / "vendored_clone" / ".gitignore").write_text("*.py\n")
        (root / ".claude" / "worktrees" / "agent-1" / ".gitignore").write_text("src\n")
        spec = load_gitignore_spec(root)
        assert spec is None  # nothing from the nested trees leaked in
        assert {
            p.relative_to(root).as_posix() for p in discover_source_files(root)
        } == (EXPECTED)

    def test_scan_dominant_language_ignores_worktree_copies(self, tmp_path):
        from mcp_server.detect import _scan_dominant_language

        root = tmp_path / "p"
        root.mkdir()
        (root / ".git").mkdir()
        _write(root / "one.py")
        for i in range(8):  # a pile of Rust that exists only in a worktree
            _write(root / ".claude" / "worktrees" / "w" / f"r{i}.rs", "fn x(){}")
        (root / ".claude" / "worktrees" / "w" / ".git").write_text("gitdir: z\n")
        assert _scan_dominant_language(root) == "python"

    def test_scan_dominant_language_legacy_fallback(self, tmp_path):
        """The depth-limited walker that replaced ``rglob`` (discovery failed)."""
        from mcp_server.detect import _scan_dominant_language

        root = tmp_path / "p"
        root.mkdir()
        (root / ".git").mkdir()
        _write(root / "one.py")
        for i in range(8):
            _write(root / "clone" / f"r{i}.rs", "fn x(){}")
        (root / "clone" / ".git").mkdir()
        with patch(
            "mcp_server.gitignore.discover_source_files", side_effect=RuntimeError
        ):
            assert _scan_dominant_language(root) == "python"

    def test_js_ts_disambiguation_ignores_worktree_ts(self, tmp_path):
        from mcp_server.detect import _disambiguate_js_ts

        root = tmp_path / "p"
        root.mkdir()
        _write(root / "index.js", "x")
        _write(root / ".worktrees" / "w" / "a.ts", "x")
        assert _disambiguate_js_ts(root) == "javascript"
        _write(root / "real.ts", "x")
        assert _disambiguate_js_ts(root) == "typescript"

    def test_detect_watched_dirs_legacy_scan_skips_nested_checkouts(self, tmp_path):
        from mcp_server.detect import detect_watched_dirs

        root = tmp_path / "p"
        root.mkdir()
        _write(root / "app" / "a.py")
        _write(root / "other_clone" / "b.py")
        (root / "other_clone" / ".git").mkdir()
        with patch(
            "mcp_server.gitignore.discover_source_files", side_effect=RuntimeError
        ):
            assert detect_watched_dirs(root, "python") == ["app"]


# ------------------------------------------------------------------- purge


class TestPurgeOfPreviouslyIndexedRows:
    def _bloat(self, root: Path, db_path: str) -> None:
        """Index the excluded copies the way the old walker did: by hand."""
        db = SQLiteGraph(db_path)
        for rel in (
            ".claude/worktrees/agent-1/src/app.py",
            ".worktrees/feat/src/app.py",
            "vendored_clone/lib.py",
            "src/deep/sibling/x.py",
        ):
            nid = f"file:{rel}"
            db.add_node(nid, "file", Path(rel).name, rel, layer="core")
            db.add_symbol(f"{nid}::f", nid, "f", "function", calls="[]")
            db.update_file_hash(rel, "stale")
        db.add_edge(
            "file:.worktrees/feat/src/app.py", "file:vendored_clone/lib.py", "imports"
        )
        db.close()

    def test_generate_purges_excluded_rows_and_their_children(self, tmp_path):
        root = _make_project(tmp_path / "p")
        db_path = str(tmp_path / "g.db")
        generate_graph_sqlite(str(root), db_path, full=True)
        self._bloat(root, db_path)

        res = generate_graph_sqlite(str(root), db_path)

        db = SQLiteGraph(db_path)
        assert {n["file_path"] for n in db.list_file_nodes()} == EXPECTED
        assert res["nodes_removed"] == 4
        left = sqlite3.connect(db_path)
        stray_symbols = left.execute(
            "SELECT COUNT(*) FROM symbols WHERE file_node_id NOT IN "
            "(SELECT id FROM nodes)"
        ).fetchone()[0]
        stray_edges = left.execute(
            "SELECT COUNT(*) FROM edges WHERE source_id NOT IN (SELECT id FROM nodes)"
            " OR target_id NOT IN (SELECT id FROM nodes)"
        ).fetchone()[0]
        left.close()
        db.close()
        assert (stray_symbols, stray_edges) == (0, 0)
        assert set(res["removed_paths"]) >= {
            ".claude/worktrees/agent-1/src/app.py",
            "vendored_clone/lib.py",
        }

    def test_cmd_incremental_purges_even_when_nothing_changed(self, indexed_project):
        """The next index pass shrinks the index; no file edit required."""
        from indexer.index_codebase import cmd_incremental

        project, data_dir, db = indexed_project
        db_path = str(data_dir / "graph" / "graph.db")
        db.close()
        cmd_incremental(quiet=True)  # a normal pass; hashes now current
        self._bloat(project, db_path)

        cmd_incremental(quiet=True)  # nothing changed on disk

        check = SQLiteGraph(db_path)
        paths = {n["file_path"] for n in check.list_file_nodes()}
        stale_hashes = {
            p for p in check.get_all_file_hashes() if "worktrees" in p or "clone" in p
        }
        check.close()
        assert paths == EXPECTED
        assert stale_hashes == set()


def test_skip_names_apply_below_the_root_not_to_its_parents(tmp_path):
    """A project that lives under a folder called ``build`` still indexes.

    The old walker matched skip names against the ABSOLUTE path, so such a
    project produced an empty graph.
    """
    root = tmp_path / "build" / "Library" / "proj"
    _write(root / "a.py")
    assert walk_source_files(str(root), [".py"]) == ["a.py"]
