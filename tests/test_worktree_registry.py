"""A linked git worktree is never a project (4.3.0).

Measured on a real machine with 4.2.0: 106 listed projects, 90 of them stale
(86 git worktrees, mostly ``.claude/worktrees/agent-*``), and 165
``projects/*_worktrees_*`` directories holding nothing but rebuildable
``graph.db`` / ``fixes.db``, 152 of them for worktrees that no longer exist.

Pinned here, against REAL git repositories and worktrees in a temp HOME:

* using a worktree never creates a top-level project dir or a global.db row;
  its caches land under ``<main-key>/worktrees/<worktree-key>/``; memory stays
  in the main checkout;
* the automatic GC removes dead and expired caches and keeps live, locked and
  current ones, throttled, and deletes only inside ``worktrees/``;
* the one-time cleanup removes exactly the cache-only dirs and the worktree /
  vanished-path rows, keeps anything that holds memory, is idempotent and
  writes a manifest;
* read-only commands create no directories;
* ``codevira projects`` hides stale rows by default and ``--all`` shows them.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

import mcp_server.paths as paths
from mcp_server import _project_inventory as inv
from mcp_server import worktree_registry as wr
from mcp_server.paths import _sanitize_path_key as key_of
from tests._symlinks import symlink_or_skip

DAY = 86400


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    h = tmp_path / "cvhome"
    h.mkdir()
    monkeypatch.setattr(paths, "get_global_home", lambda: h)
    monkeypatch.setenv("CODEVIRA_HOME", str(h))
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    monkeypatch.delenv("CODEVIRA_WORKTREE_ISOLATED", raising=False)
    monkeypatch.setattr(paths, "_get_git_remote_url", lambda p: None)
    paths.invalidate_data_dir_cache()
    return h


@pytest.fixture
def repo(tmp_path, home):
    """A real repo whose project is initialised (centralized config.yaml)."""
    main = tmp_path / "proj"
    main.mkdir()
    _git(main, "init", "-q")
    _git(main, "config", "user.email", "t@t.co")
    _git(main, "config", "user.name", "t")
    (main / "app.py").write_text("def hello():\n    return 1\n")
    (main / ".gitignore").write_text(".codevira/\n.codevira-cache/\n")
    _git(main, "add", ".")
    _git(main, "commit", "-qm", "init")
    (main / ".codevira").mkdir()
    (main / ".codevira" / "decisions.jsonl").write_text('{"id":"D1"}\n')
    data = home / "projects" / key_of(main)
    data.mkdir(parents=True)
    (data / "config.yaml").write_text("project:\n  name: proj\n")
    return main


def _worktree(repo: Path, name: str) -> Path:
    wt = repo.parent / name
    _git(repo, "worktree", "add", "-q", str(wt), "-b", f"b-{name}")
    return wt


def _bind(monkeypatch, root: Path) -> None:
    monkeypatch.chdir(root)
    paths.invalidate_data_dir_cache()


def _make_cache(main: Path, wt: Path, *, age_days: float = 0) -> Path:
    d = paths.worktree_cache_dir(main, wt)
    (d / "graph").mkdir(parents=True)
    f = d / "graph" / "graph.db"
    f.write_bytes(b"x" * 64)
    if age_days:
        t = time.time() - age_days * DAY
        os.utime(f, (t, t))
        os.utime(d, (t, t))
    return d


def _tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


# ---------------------------------------------------------------------------
# 1 + 2. A worktree is never a project; its caches live under the main project
# ---------------------------------------------------------------------------


class TestWorktreeIsNotAProject:
    def test_identity_is_the_main_checkout(self, repo, tmp_path):
        wt = _worktree(repo, "wt1")
        assert paths.linked_worktree_main(wt) == repo.resolve()
        assert paths.project_identity_root(wt) == repo.resolve()
        assert paths.linked_worktree_main(repo) is None
        assert paths.is_linked_worktree(wt) and not paths.is_linked_worktree(repo)

    def test_isolated_env_keeps_old_behaviour(self, repo, monkeypatch):
        wt = _worktree(repo, "wt1")
        monkeypatch.setenv("CODEVIRA_WORKTREE_ISOLATED", "1")
        assert not paths.is_linked_worktree(wt)

    def test_caches_land_under_main_and_no_top_level_dir_appears(
        self, repo, home, monkeypatch
    ):
        from indexer.graph_generator import generate_graph_sqlite

        wt = _worktree(repo, "wt1")
        _bind(monkeypatch, wt)
        before = {p.name for p in (home / "projects").iterdir()}

        gdir = paths.get_graph_dir()
        assert gdir == home / "projects" / key_of(repo) / "worktrees" / key_of(wt) / (
            "graph"
        )
        # config / data dir is the MAIN project's, not a worktree-keyed one
        assert paths.get_data_dir() == home / "projects" / key_of(repo)

        gdir.mkdir(parents=True)
        generate_graph_sqlite(str(wt), str(gdir / "graph.db"))
        assert (gdir / "graph.db").is_file()

        # Worktree-keyed top-level dir was never created.
        assert not (home / "projects" / key_of(wt)).exists()
        assert {p.name for p in (home / "projects").iterdir()} == before

    def test_fix_history_is_shared_with_the_main_project(self, repo, home):
        from indexer import fix_history

        wt = _worktree(repo, "wt1")
        assert fix_history._db_path(wt) == fix_history._db_path(repo)
        assert fix_history._db_path(wt) == (
            home / "projects" / key_of(repo) / "graph" / "fixes.db"
        )

    def test_fix_history_write_from_a_worktree_makes_no_worktree_dir(self, repo, home):
        from indexer import fix_history

        wt = _worktree(repo, "wt1")
        conn, _lock = fix_history._connect_locked(wt)
        conn.close()
        fix_history._conn_cache.clear()
        assert (home / "projects" / key_of(repo) / "graph" / "fixes.db").is_file()
        assert not (home / "projects" / key_of(wt)).exists()

    def test_memory_still_lives_in_the_main_checkout(self, repo):
        from mcp_server.storage import paths as sp

        wt = _worktree(repo, "wt1")
        assert (
            sp.decisions_path(wt).resolve()
            == (repo / ".codevira" / "decisions.jsonl").resolve()
        )

    def test_main_checkout_caches_are_unchanged(self, repo, home, monkeypatch):
        _bind(monkeypatch, repo)
        assert paths.get_graph_dir() == home / "projects" / key_of(repo) / "graph"

    def test_global_db_refuses_a_worktree_but_takes_the_main(self, repo, home):
        from indexer.global_db import GlobalDB

        wt = _worktree(repo, "wt1")
        gdb = GlobalDB(home / "global.db")
        try:
            assert gdb.register_project(str(wt), "wt1", "python") is False
            assert gdb.register_project(str(repo), "proj", "python") is True
            rows = [r[0] for r in gdb.conn.execute("SELECT path FROM projects")]
        finally:
            gdb.close()
        assert rows == [str(repo)]

    def test_isolated_worktree_may_register(self, repo, home, monkeypatch):
        from indexer.global_db import GlobalDB

        wt = _worktree(repo, "wt1")
        monkeypatch.setenv("CODEVIRA_WORKTREE_ISOLATED", "1")
        gdb = GlobalDB(home / "global.db")
        try:
            assert gdb.register_project(str(wt), "wt1", "python") is True
        finally:
            gdb.close()

    def test_background_init_in_a_worktree_registers_nothing(
        self, repo, home, monkeypatch
    ):
        import threading

        from mcp_server import auto_init

        wt = _worktree(repo, "wt1")
        _bind(monkeypatch, wt)
        monkeypatch.setattr(
            "indexer.index_codebase.start_background_full_index",
            lambda *a, **k: threading.Thread(target=lambda: None),
        )
        prog: dict = {}
        auto_init._run_background_init(wt, paths.get_data_dir(), prog)

        assert prog.get("status") == "ready", prog
        assert not (home / "global.db").exists()
        assert not (home / "projects" / key_of(wt)).exists()
        assert (paths.get_graph_dir() / "graph.db").is_file()
        # the main project's config / metadata were not rewritten for the worktree
        assert not (home / "projects" / key_of(repo) / "metadata.json").exists()

    def test_init_in_a_worktree_is_refused_with_a_pointer_to_main(
        self, repo, monkeypatch, capsys
    ):
        from mcp_server import cli

        wt = _worktree(repo, "wt1")
        _bind(monkeypatch, wt)
        with pytest.raises(SystemExit) as exc:
            cli.cmd_init()
        assert exc.value.code == 1
        assert str(repo.resolve()) in capsys.readouterr().err

    def test_opt_in_of_the_main_checkout_covers_its_worktrees(self, repo, monkeypatch):
        from mcp_server import opt_in

        wt = _worktree(repo, "wt1")
        opt_in.invalidate_opt_in_cache()
        assert opt_in.is_project_opted_in(wt)


# ---------------------------------------------------------------------------
# 3. Automatic GC
# ---------------------------------------------------------------------------


class TestGarbageCollection:
    def _scene(self, repo):
        live = _worktree(repo, "live")
        locked = _worktree(repo, "locked")
        _git(repo, "worktree", "lock", str(locked))
        current = _worktree(repo, "current")
        expired = _worktree(repo, "expired")
        dead = _worktree(repo, "dead")
        caches = {
            "live": _make_cache(repo, live),
            "locked": _make_cache(repo, locked, age_days=90),
            "current": _make_cache(repo, current, age_days=90),
            "expired": _make_cache(repo, expired, age_days=45),
            "dead": _make_cache(repo, dead),
        }
        # make `dead` really gone from git's point of view
        _git(repo, "worktree", "remove", "--force", str(dead))
        _git(repo, "worktree", "prune")
        return current, caches

    def test_removes_dead_and_expired_keeps_live_locked_current(self, repo, home):
        current, caches = self._scene(repo)
        res = wr.gc_worktree_caches(repo, current_worktree=current)
        assert res["ran"]
        assert not caches["dead"].exists()
        assert not caches["expired"].exists()
        assert caches["live"].is_dir()
        assert caches["locked"].is_dir()  # locked + 90 days old: still kept
        assert caches["current"].is_dir()  # in use + 90 days old: still kept
        assert {r["key"]: r["reason"] for r in res["removed"]} == {
            caches["dead"].name: "worktree gone",
            caches["expired"].name: "expired",
        }

    def test_ttl_is_configurable(self, repo, home, monkeypatch):
        live = _worktree(repo, "live")
        c = _make_cache(repo, live, age_days=3)
        monkeypatch.setenv(wr.TTL_ENV, "2")
        wr.gc_worktree_caches(repo, force=True)
        assert not c.exists()

    def test_is_throttled_to_once_a_day(self, repo, home):
        wt = _worktree(repo, "wt")
        first = wr.gc_worktree_caches(repo)
        assert first["ran"] is False  # no caches: nothing to do, nothing created
        assert not (home / "projects" / key_of(repo) / "worktrees").exists()

        c = _make_cache(repo, wt)
        _git(repo, "worktree", "remove", "--force", str(wt))
        _git(repo, "worktree", "prune")
        assert wr.gc_worktree_caches(repo)["ran"] is True  # stamps
        c2 = _make_cache(repo, repo.parent / "ghostwt")
        again = wr.gc_worktree_caches(repo)
        assert again == {**again, "ran": False, "reason": "throttled"}
        assert c2.exists()
        # ...until the stamp is more than 24 h old
        stamp = c2.parent / wr.GC_STAMP_NAME
        old = time.time() - 2 * DAY
        os.utime(stamp, (old, old))
        assert wr.gc_worktree_caches(repo)["ran"] is True
        assert not c2.exists() and not c.exists()

    def test_nothing_is_removed_when_git_cannot_answer(self, repo, home, monkeypatch):
        dead = _make_cache(repo, repo.parent / "gone")
        monkeypatch.setattr(wr, "list_worktrees", lambda main: None)
        res = wr.gc_worktree_caches(repo, force=True)
        assert res["ran"] is False and dead.is_dir()

    def test_a_dir_with_an_unknown_file_is_kept(self, repo, home):
        dead = _make_cache(repo, repo.parent / "gone")
        (dead / "notes.md").write_text("mine")
        res = wr.gc_worktree_caches(repo, force=True)
        assert dead.is_dir() and res["removed"] == []

    def test_never_deletes_outside_worktrees(self, repo, home, tmp_path):
        root = paths.worktree_caches_root(repo)
        root.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep")
        symlink_or_skip(root / "evil", outside)

        res = wr.gc_worktree_caches(repo, force=True)
        assert (outside / "precious.txt").read_text() == "keep"
        assert res["removed"] == []
        # direct calls to the one deleting function refuse everything else too
        assert wr._remove_cache_dir(root, outside) is False
        assert wr._remove_cache_dir(root, root) is False
        assert wr._remove_cache_dir(root, root.parent) is False
        sibling = root.parent / "graph"
        sibling.mkdir()
        assert wr._remove_cache_dir(root, sibling) is False
        assert sibling.is_dir() and outside.is_dir()

    def test_background_gc_runs_with_the_project_bound(self, repo, home, monkeypatch):
        dead = _make_cache(repo, repo.parent / "gone")
        _bind(monkeypatch, repo)
        t = wr.start_background_gc()
        assert t is not None
        t.join(10)
        assert not dead.exists()

    def test_gc_can_be_switched_off(self, repo, home, monkeypatch):
        monkeypatch.setenv(wr.DISABLE_ENV, "1")
        assert wr.start_background_gc(repo) is None

    def test_daemon_startup_starts_gc(self, repo, home, monkeypatch):
        from mcp_server.daemon import ProjectRegistry

        calls = []
        monkeypatch.setattr(
            wr, "start_background_gc", lambda root=None: calls.append(root)
        )
        _bind(monkeypatch, repo)
        reg = ProjectRegistry(watchers=False)
        monkeypatch.setenv("CODEVIRA_NO_GIT_SCAN", "1")
        reg._startup(repo.resolve())
        assert calls == [repo.resolve()]


# ---------------------------------------------------------------------------
# 4. One-time cleanup, modelled on the real machine's layout
# ---------------------------------------------------------------------------


def _db(home: Path, rows: list[tuple[str, str]]) -> None:
    conn = sqlite3.connect(home / "global.db")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS projects (path TEXT PRIMARY KEY, name TEXT NOT "
        "NULL, language TEXT, git_remote TEXT, "
        "last_synced_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
    )
    for p, n in rows:
        conn.execute("INSERT INTO projects (path, name) VALUES (?, ?)", (p, n))
    conn.commit()
    conn.close()


def _rows(home: Path) -> set[str]:
    conn = sqlite3.connect(home / "global.db")
    try:
        return {r[0] for r in conn.execute("SELECT path FROM projects")}
    finally:
        conn.close()


def _dir(home: Path, path: str | Path, files: dict[str, str]) -> Path:
    d = home / "projects" / key_of(path)
    for name, body in files.items():
        f = d / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    return d


@pytest.fixture
def machine(repo, home, tmp_path):
    """The user's real layout, in miniature."""
    live_wt = _worktree(repo, "live-wt")  # exists: registered AND cached
    dead_wt = tmp_path / "gone-wt"  # no longer exists: cached only
    gone_dir = tmp_path / "deleted-project"  # no longer exists, no data dir
    renamed_old = tmp_path / "old-name"  # renamed: its data dir holds memory

    d = {
        "tracked": home / "projects" / key_of(repo),
        "live_wt": _dir(
            home, live_wt, {"graph/graph.db": "g", "graph/graph.db-wal": "w"}
        ),
        "dead_wt": _dir(
            home, dead_wt, {"graph/fixes.db": "f", "graph/fixes.db-shm": "s"}
        ),
        "ghost": _dir(home, tmp_path / "ghost-proj", {"graph/fixes.db": "f"}),
        "empty": _dir(home, tmp_path / "empty-proj", {}),
        "renamed": _dir(
            home,
            renamed_old,
            {
                "roadmap.yaml": "phases: []",
                "decisions.jsonl": '{"id":"D1"}\n',
                "metadata.json": json.dumps({"original_path": str(renamed_old)}),
                "graph/graph.db": "g",
            },
        ),
        "unknown_file": _dir(
            home, tmp_path / "odd", {"graph/graph.db": "g", "notes.md": "mine"}
        ),
    }
    d["empty"].mkdir(parents=True, exist_ok=True)
    d["renamed_path"] = str(renamed_old)
    (d["tracked"] / "decisions.jsonl").write_text('{"id":"D1"}\n')
    (d["tracked"] / "graph").mkdir(exist_ok=True)
    (d["tracked"] / "graph" / "graph.db").write_text("g")
    _db(
        home,
        [
            (str(repo), "proj"),  # tracked, real
            (str(live_wt), "live-wt"),  # worktree row (path exists)
            (str(gone_dir), "deleted-project"),  # orphan row, no dir
            (str(renamed_old), "old-name"),  # path gone BUT memory dir exists
        ],
    )
    return d


class TestRegistryCleanup:
    def test_removes_exactly_the_right_things(self, machine, home, repo):
        res = wr.run_registry_cleanup(force=True)
        assert res["ran"]
        projects = {p.name for p in (home / "projects").iterdir()}
        # kept
        assert machine["tracked"].name in projects
        assert machine["renamed"].name in projects  # holds roadmap/decisions
        assert machine["unknown_file"].name in projects  # unknown file => keep
        # removed
        for gone in ("live_wt", "dead_wt", "ghost", "empty"):
            assert machine[gone].name not in projects, gone
        # rows: worktree + orphan-without-memory removed; real + memory-holder kept
        assert _rows(home) == {str(repo), machine["renamed_path"]}
        assert (machine["renamed"] / "roadmap.yaml").read_text() == "phases: []"
        assert (machine["renamed"] / "decisions.jsonl").is_file()

    def test_writes_a_manifest(self, machine, home):
        res = wr.run_registry_cleanup(force=True)
        manifest = json.loads(Path(res["manifest"]).read_text())
        assert Path(res["manifest"]).parent == home / "logs"
        assert Path(res["manifest"]).name.startswith("prune-")
        removed_slugs = {d["slug"] for d in manifest["removed"]["dirs"]}
        assert removed_slugs == {
            machine[k].name for k in ("live_wt", "dead_wt", "ghost", "empty")
        }
        assert {r["why"] for r in manifest["removed"]["rows"]} == {
            "linked git worktree",
            "path no longer exists, no memory",
        }
        kept = {d["slug"]: d["why"] for d in manifest["kept_dirs"]}
        assert kept[machine["renamed"].name] == "holds memory"
        assert kept[machine["unknown_file"].name] == "holds memory"

    def test_is_idempotent(self, machine, home):
        wr.run_registry_cleanup(force=True)
        snapshot = (_tree(home), _rows(home))
        second = wr.run_registry_cleanup(force=True)
        assert second["removed"] == {"dirs": [], "rows": []}
        assert "manifest" not in second
        assert (_tree(home) - {p for p in _tree(home) if p.startswith("logs")}) == (
            snapshot[0] - {p for p in snapshot[0] if p.startswith("logs")}
        )
        assert _rows(home) == snapshot[1]

    def test_dry_run_changes_nothing(self, machine, home):
        before = (_tree(home), _rows(home))
        res = wr.run_registry_cleanup(dry_run=True)
        assert res["plan"]["remove_dirs"] and res["plan"]["remove_rows"]
        assert (_tree(home), _rows(home)) == before

    def test_is_throttled_once_a_day(self, machine, home):
        assert wr.run_registry_cleanup()["ran"]
        assert wr.run_registry_cleanup()["reason"] == "throttled"

    def test_the_running_project_is_never_removed(self, repo, home):
        mine = _dir(home, repo, {"graph/graph.db": "g"})
        for f in (mine / "config.yaml",):
            f.unlink(missing_ok=True)  # not yet registered, cache only
        (home / "global.db").unlink(missing_ok=True)
        wr.run_registry_cleanup(force=True, protect_slugs={mine.name})
        assert mine.is_dir()

    def test_startup_migration_runs_it_and_protects_the_current_project(
        self, machine, home, repo, monkeypatch
    ):
        from mcp_server import migrate

        _bind(monkeypatch, repo)
        assert migrate._mig_v430_prune_worktree_registry(repo) is True
        assert not machine["ghost"].exists()
        assert machine["tracked"].is_dir()
        assert "v430_prune_worktree_registry" in migrate._ALWAYS_RERUN

    def test_inventory_agrees_after_cleanup(self, machine, home):
        before = inv.summarize(inv.enumerate_projects())
        assert before["stale"] >= 4
        wr.run_registry_cleanup(force=True)
        after = inv.summarize(inv.enumerate_projects())
        assert after["stale"] == 0
        assert after["tracked"] >= 1

    def test_an_isolated_worktree_row_is_a_normal_project(
        self, repo, home, monkeypatch
    ):
        wt = _worktree(repo, "iso")
        _db(home, [(str(wt), "iso")])
        monkeypatch.setenv("CODEVIRA_WORKTREE_ISOLATED", "1")
        wr.run_registry_cleanup(force=True)
        assert str(wt) in _rows(home)


# ---------------------------------------------------------------------------
# 5. Read-only paths create nothing
# ---------------------------------------------------------------------------


class TestReadOnlyPathsCreateNothing:
    def test_inventory_projects_and_ghost_check(self, machine, home, capsys):
        from mcp_server._ghost_check import check_ghost_projects
        from mcp_server.cli_projects import cmd_projects

        before = _tree(home)
        inv.enumerate_projects()
        cmd_projects()
        cmd_projects(output_json=True)
        cmd_projects(show_all=True)
        check_ghost_projects()
        capsys.readouterr()
        assert _tree(home) == before

    def test_a_worktree_session_only_reading_creates_no_project_dir(
        self, repo, home, monkeypatch
    ):
        wt = _worktree(repo, "wt1")
        _bind(monkeypatch, wt)
        before = {p.name for p in (home / "projects").iterdir()}
        # resolving paths is pure
        paths.get_graph_dir()
        paths.get_codeindex_dir()
        paths.get_data_dir()
        from mcp_server.doctor import check_graph_db

        check_graph_db()
        assert {p.name for p in (home / "projects").iterdir()} == before
        assert not (home / "projects" / key_of(wt)).exists()
        assert not paths.worktree_caches_root(repo).exists()

    def test_gc_with_no_caches_creates_nothing(self, repo, home):
        before = _tree(home)
        wr.gc_worktree_caches(repo)
        assert _tree(home) == before

    def test_graph_read_tools_do_not_create_a_cache_dir(self, repo, home, monkeypatch):
        """get_node / query_graph on a worktree that was never indexed answer
        'not indexed' without minting its graph directory."""
        from mcp_server.tools import graph as g

        wt = _worktree(repo, "wt1")
        _bind(monkeypatch, wt)
        before = _tree(home)
        for call in (
            lambda: g.get_node("app.py"),
            lambda: g.query_graph("app.py", query_type="callers"),
        ):
            try:
                call()
            except Exception:  # noqa: BLE001 -- only side effects matter here
                pass
        assert _tree(home) == before


# ---------------------------------------------------------------------------
# 6. `codevira projects`
# ---------------------------------------------------------------------------


class TestProjectsCommand:
    def _run(self, monkeypatch, capsys, *, show_all=False):
        from mcp_server import cli_projects

        monkeypatch.setenv("COLUMNS", "240")
        seen: list = []
        orig = cli_projects._print_table

        def spy(entries, summary, **kw):
            seen.extend(entries)
            return orig(entries, summary, **kw)

        monkeypatch.setattr(cli_projects, "_print_table", spy)
        # pytest tmp dirs are "ephemeral" and hidden by their own rule; this
        # class is about the stale / cache-only rule.
        monkeypatch.setattr(cli_projects, "_is_ephemeral_entry", lambda e: False)
        cli_projects.cmd_projects(show_all=show_all)
        return seen, capsys.readouterr().out

    def test_default_hides_stale_and_says_so(self, machine, monkeypatch, capsys):
        seen, out = self._run(monkeypatch, capsys)
        assert {e.status for e in seen} <= {"tracked", "ghost", "orphan"}
        assert all(e.slug != machine["dead_wt"].name for e in seen)
        assert "hidden" in out and "--all" in out
        assert "stale (hidden)" in out

    def test_default_table_shows_project_names_at_80_columns(
        self, repo, home, monkeypatch, capsys
    ):
        """At 80 columns the old table squeezed the project column to zero
        width: the list showed ticks and sizes but no project names."""
        import functools

        import rich.console

        monkeypatch.setattr(
            rich.console,
            "Console",
            functools.partial(rich.console.Console, width=80),
        )
        _db(home, [(str(repo), "proj")])
        _seen, out = self._run(monkeypatch, capsys)
        assert max(len(line) for line in out.splitlines()) <= 80
        assert str(repo)[:14] in out, out

    def test_all_shows_everything(self, machine, monkeypatch, capsys):
        seen, out = self._run(monkeypatch, capsys, show_all=True)
        slugs = {e.slug for e in seen}
        assert machine["dead_wt"].name in slugs and machine["ghost"].name in slugs
        assert "hidden —" not in out

    def test_worktree_cache_count_is_reported_per_project(
        self, repo, home, monkeypatch, capsys
    ):
        _db(home, [(str(repo), "proj")])
        _make_cache(repo, repo.parent / "a")
        _make_cache(repo, repo.parent / "b")
        seen, _out = self._run(monkeypatch, capsys)
        (proj,) = [e for e in seen if e.canonical_path == str(repo)]
        assert proj.worktree_caches == 2 and proj.status == "tracked"

    def test_worktree_registry_row_is_not_listed_as_a_project(
        self, repo, home, monkeypatch, capsys
    ):
        wt = _worktree(repo, "wt1")
        _db(home, [(str(repo), "proj"), (str(wt), "wt1")])
        seen, _out = self._run(monkeypatch, capsys)
        assert [e.canonical_path for e in seen] == [str(repo)]
        full = inv.enumerate_projects()
        assert next(e for e in full if e.canonical_path == str(wt)).status == "stale"

    def test_doctor_agrees_with_projects(self, machine, home):
        from mcp_server._ghost_check import check_ghost_projects
        from mcp_server.doctor import _PASS

        counts = inv.summarize(inv.enumerate_projects())
        res = check_ghost_projects()
        assert (counts["ghost"] == 0) == (res.state == _PASS)
        # the cache-only dirs doctor offers to tidy are exactly prune's set
        assert len(inv.empty_stale_dirs(inv.enumerate_projects())) >= 4


class TestFixHistoryRead:
    def test_lookup_in_a_project_never_initialised_creates_nothing(
        self, tmp_path, home, monkeypatch
    ):
        from indexer import fix_history

        monkeypatch.delenv("CODEVIRA_AUTO_ADOPT", raising=False)
        plain = tmp_path / "plain"
        plain.mkdir()
        _git(plain, "init", "-q")
        before = _tree(home)
        assert fix_history.lookup(plain, "a.py") == []
        assert _tree(home) == before

    def test_lookup_in_an_initialised_project_still_works(self, repo, home):
        from indexer import fix_history

        fix_history.record_fix(repo, "app.py", 1, 2, "fixed it")
        assert [r["description"] for r in fix_history.lookup(repo, "app.py")] == [
            "fixed it"
        ]
        fix_history._conn_cache.clear()


def test_cleanup_rechecks_a_dir_right_before_deleting_it(home, monkeypatch):
    """A dir that was cache-only when planned but gained a real file before the
    delete (a still-running older server wrote to it) must be kept."""
    from mcp_server import worktree_registry as w

    projects = home / "projects"
    victim = projects / "Users_x_gone_wt_12345678"
    (victim / "graph").mkdir(parents=True)
    (victim / "graph" / "graph.db").write_bytes(b"cache")

    real_plan = w.plan_registry_cleanup

    def plan_then_write(*a, **k):
        plan = real_plan(*a, **k)
        (victim / "decisions.jsonl").write_text('{"id": "D1"}\n')
        return plan

    monkeypatch.setattr(w, "plan_registry_cleanup", plan_then_write)
    result = w.run_registry_cleanup(force=True)
    assert result.get("ran"), result
    assert [d["slug"] for d in result["plan"]["remove_dirs"]] == [victim.name]
    assert (victim / "decisions.jsonl").is_file()
    assert result["removed"]["dirs"] == []


def test_cleanup_drops_a_row_naming_codeviras_own_data_dir_and_keeps_the_dir(home):
    """An old registration bug stored a project's DATA dir as a project path.
    Only that row goes; the directory is the real project's memory and stays."""
    from mcp_server import worktree_registry as w
    from mcp_server.doctor import _bad_registry_rows

    real = home.parent / "realproj"
    (real / ".git").mkdir(parents=True)
    data = home / "projects" / paths._sanitize_path_key(real)
    data.mkdir(parents=True)
    (data / "decisions.jsonl").write_text('{"id": "D1"}\n')
    (data / "config.yaml").write_text("project:\n  name: realproj\n")
    _db(home, [(str(real), "realproj"), (str(data), "realproj-dup")])

    assert [p for p, _ in _bad_registry_rows()] == [str(data)]
    plan = w.plan_registry_cleanup().to_dict()
    assert [r["path"] for r in plan["remove_rows"]] == [str(data)]
    assert plan["remove_dirs"] == []

    w.run_registry_cleanup(force=True)
    assert (data / "decisions.jsonl").is_file()
    assert _bad_registry_rows() == []
    left = [r["path"] for r in w._read_rows(paths.get_global_db_path())]
    assert left == [str(real)]
