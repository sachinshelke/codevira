"""The incremental graph update must equal a full rebuild, always.

The oracle: drive a temp project through a randomized sequence of edits (add a
file, change a function, rename, delete, rewrite imports so cross-file edges
move, create/remove a package that changes how an import resolves, break and
repair syntax). After EVERY incremental pass (``cmd_incremental``, the real
path the watcher takes) the graph is compared, nodes, symbols, import edges
and call edges, with a graph built from scratch over the same tree
(``generate_graph_sqlite(full=True)`` into a separate database).

If the incremental path ever skips an edge it should have recomputed, the
sequences below find it. ``TestTheOracleHasTeeth`` breaks the recompute on
purpose and requires the oracle to notice.
"""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path

import pytest

from indexer import graph_generator as gg
from indexer.graph_generator import generate_graph_sqlite

FUNC_POOL = [f"f{i}" for i in range(8)]  # few names: collisions across files
MODULES = [f"m{i}" for i in range(9)]


# ----------------------------------------------------------- the graph dump


def dump(db_path: str) -> dict[str, list[tuple]]:
    """Everything the generator owns, normalized and sorted."""
    conn = sqlite3.connect(db_path)
    try:

        def rows(sql: str) -> list[tuple]:
            return sorted(conn.execute(sql).fetchall(), key=repr)

        return {
            "nodes": rows(
                "SELECT id, kind, name, file_path, role, type, rules, key_functions,"
                " dependencies, stability, do_not_revert, layer FROM nodes"
            ),
            "symbols": rows(
                "SELECT id, file_node_id, name, kind, signature, parameters,"
                " return_type, start_line, end_line, docstring, is_public, calls"
                " FROM symbols"
            ),
            "edges": rows("SELECT source_id, target_id, kind, line FROM edges"),
            "call_edges": rows("SELECT caller_id, callee_id, line FROM call_edges"),
        }
    finally:
        conn.close()


def diff(inc: dict, ref: dict) -> str | None:
    for table in ("nodes", "symbols", "edges", "call_edges"):
        a, b = inc[table], ref[table]
        if a != b:
            only_inc = [r for r in a if r not in b][:3]
            only_ref = [r for r in b if r not in a][:3]
            return (
                f"{table} differ: incremental-only={only_inc} "
                f"full-rebuild-only={only_ref}"
            )
    return None


# ----------------------------------------------------------- project edits


class Sim:
    """A small Python package that edits itself at random."""

    def __init__(self, root: Path, rng: random.Random) -> None:
        self.root = root
        self.rng = rng
        (root / "pkg").mkdir(parents=True)
        (root / "pkg" / "__init__.py").write_text('"""Package."""\n')
        # name -> spec
        self.mods: dict[str, dict] = {}
        for name in rng.sample(MODULES, 4):
            self._set(name, self._new_spec(name))

    # -- content ---------------------------------------------------------
    def _new_spec(self, own: str) -> dict:
        r = self.rng
        return {
            "doc": f"Module {own} v{r.randint(0, 99)}",
            "imports": self._pick_imports(own),
            "funcs": {
                fn: [r.choice(FUNC_POOL) for _ in range(r.randint(0, 3))]
                for fn in r.sample(FUNC_POOL, r.randint(1, 4))
            },
            "broken": False,
        }

    def _pick_imports(self, own: str) -> list[tuple[str, str]]:
        r = self.rng
        others = [m for m in MODULES if m != own]
        out = []
        for target in r.sample(others, r.randint(0, 3)):
            style = r.choice(["from_pkg", "dotted", "from_mod", "rel", "rel_mod"])
            out.append((style, target))
        return out

    @staticmethod
    def render(spec: dict) -> str:
        if spec["broken"]:
            return "def (:\n"
        lines = [f'"""{spec["doc"]}"""']
        for style, t in spec["imports"]:
            lines.append(
                {
                    "from_pkg": f"from pkg import {t}",
                    "dotted": f"import pkg.{t}",
                    "from_mod": f"from pkg.{t} import {FUNC_POOL[0]}",
                    "rel": f"from . import {t}",
                    "rel_mod": f"from .{t} import {FUNC_POOL[1]}",
                }[style]
            )
        for fn, calls in spec["funcs"].items():
            body = "; ".join(f"{c}()" for c in calls) or "pass"
            lines.append(f"def {fn}():\n    {body}")
        return "\n".join(lines) + "\n"

    def _set(self, name: str, spec: dict) -> None:
        self.mods[name] = spec
        (self.root / "pkg" / f"{name}.py").write_text(self.render(spec))

    # -- edits -----------------------------------------------------------
    def step(self) -> str:
        ops = [
            self.add_file,
            self.modify_function,
            self.modify_function,
            self.rename_file,
            self.delete_file,
            self.change_imports,
            self.change_imports,
            self.add_package_shadow,
            self.remove_package_shadow,
            self.touch_same_content,
            self.break_or_repair,
            self.add_nested_checkout,
        ]
        return self.rng.choice(ops)()

    def add_file(self) -> str:
        free = [m for m in MODULES if m not in self.mods]
        if not free:
            return "add_file(noop)"
        name = self.rng.choice(free)
        self._set(name, self._new_spec(name))
        return f"add {name}"

    def modify_function(self) -> str:
        if not self.mods:
            return "modify(noop)"
        name = self.rng.choice(sorted(self.mods))
        spec = self.mods[name]
        r = self.rng
        kind = r.choice(["add", "remove", "recall", "doc"])
        if kind == "add":
            spec["funcs"][r.choice(FUNC_POOL)] = [r.choice(FUNC_POOL)]
        elif kind == "remove" and len(spec["funcs"]) > 1:
            del spec["funcs"][r.choice(sorted(spec["funcs"]))]
        elif kind == "recall" and spec["funcs"]:
            spec["funcs"][r.choice(sorted(spec["funcs"]))] = [
                r.choice(FUNC_POOL) for _ in range(r.randint(0, 3))
            ]
        else:
            spec["doc"] = f"Module {name} v{r.randint(100, 999)}"
        self._set(name, spec)
        return f"modify {name} ({kind})"

    def rename_file(self) -> str:
        free = [m for m in MODULES if m not in self.mods]
        if not self.mods or not free:
            return "rename(noop)"
        old = self.rng.choice(sorted(self.mods))
        new = self.rng.choice(free)
        spec = self.mods.pop(old)
        (self.root / "pkg" / f"{old}.py").unlink()
        self._set(new, spec)
        return f"rename {old}->{new}"

    def delete_file(self) -> str:
        if len(self.mods) <= 1:
            return "delete(noop)"
        name = self.rng.choice(sorted(self.mods))
        del self.mods[name]
        (self.root / "pkg" / f"{name}.py").unlink()
        return f"delete {name}"

    def change_imports(self) -> str:
        if not self.mods:
            return "imports(noop)"
        name = self.rng.choice(sorted(self.mods))
        spec = self.mods[name]
        spec["imports"] = self._pick_imports(name)
        self._set(name, spec)
        return f"imports {name}"

    def add_package_shadow(self) -> str:
        """``pkg/<m>/__init__.py`` outranks ``pkg/<m>.py`` when resolving."""
        name = self.rng.choice(MODULES)
        d = self.root / "pkg" / name
        d.mkdir(exist_ok=True)
        (d / "__init__.py").write_text(f'"""Package {name}."""\ndef f2():\n    f3()\n')
        return f"package shadow {name}"

    def remove_package_shadow(self) -> str:
        for name in self.rng.sample(MODULES, len(MODULES)):
            d = self.root / "pkg" / name
            if d.is_dir():
                (d / "__init__.py").unlink()
                d.rmdir()
                return f"remove package {name}"
        return "remove package(noop)"

    def touch_same_content(self) -> str:
        if not self.mods:
            return "touch(noop)"
        name = self.rng.choice(sorted(self.mods))
        self._set(name, self.mods[name])
        return f"touch {name}"

    def break_or_repair(self) -> str:
        if not self.mods:
            return "break(noop)"
        name = self.rng.choice(sorted(self.mods))
        spec = self.mods[name]
        spec["broken"] = not spec["broken"]
        self._set(name, spec)
        return f"{'break' if spec['broken'] else 'repair'} {name}"

    def add_nested_checkout(self) -> str:
        """Excluded copies must never reach the graph."""
        d = self.root / ".claude" / "worktrees" / f"w{self.rng.randint(0, 2)}" / "pkg"
        d.mkdir(parents=True, exist_ok=True)
        (d / "__init__.py").write_text("")
        (d / "copy.py").write_text(
            f"def {self.rng.choice(FUNC_POOL)}():\n    {self.rng.choice(FUNC_POOL)}()\n"
        )
        (d.parent / ".git").write_text("gitdir: x\n")
        return "nested checkout"


# ------------------------------------------------------------------ harness


def _project(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    from mcp_server import paths

    project = tmp_path / "proj"
    data = project / ".codevira"
    (data / "graph").mkdir(parents=True)
    (data / "config.yaml").write_text(
        "project:\n  name: t\n  watched_dirs:\n    - .\n  file_extensions:\n"
        "    - .py\n  skip_dirs:\n    - node_modules\n"
    )
    monkeypatch.setattr(paths, "_project_dir_override", None)
    paths.reset_pinned_root()  # a test may build several projects in turn
    monkeypatch.chdir(project.resolve())
    return project, data


def run_sequence(
    seed: int,
    steps: int,
    tmp_path: Path,
    monkeypatch,
    batch: bool = True,
    mutant: dict | None = None,
) -> str | None:
    """Return a description of the first divergence, or None.

    ``mutant`` maps ``graph_generator`` attribute names to broken replacements.
    They are applied ONLY around the incremental passes, never to the
    from-scratch reference or the initial full rebuild.
    """
    from indexer.index_codebase import cmd_full_rebuild, cmd_incremental

    project, data = _project(tmp_path, monkeypatch)
    rng = random.Random(seed)
    sim = Sim(project, rng)
    db_path = str(data / "graph" / "graph.db")
    ref_path = str(tmp_path / "ref.db")

    cmd_full_rebuild(quiet=True)  # starting point: a real full rebuild
    history: list[str] = []
    for i in range(steps):
        n_edits = rng.randint(1, 3) if batch else 1
        for _ in range(n_edits):
            history.append(sim.step())
        with monkeypatch.context() as m:
            for attr, broken in (mutant or {}).items():
                m.setattr(gg, attr, broken)
            cmd_incremental(quiet=True)
        Path(ref_path).unlink(missing_ok=True)
        generate_graph_sqlite(str(project), ref_path, full=True)
        problem = diff(dump(db_path), dump(ref_path))
        if problem:
            return f"seed={seed} pass={i} after {history[-n_edits:]}: {problem}"
    return None


# -------------------------------------------------------------------- tests


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6, 7, 8])
def test_incremental_equals_full_rebuild(seed, tmp_path, monkeypatch):
    assert run_sequence(seed, 30, tmp_path, monkeypatch) is None


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_one_edit_per_pass_equals_full_rebuild(seed, tmp_path, monkeypatch):
    assert run_sequence(seed, 40, tmp_path, monkeypatch, batch=False) is None


def test_excluded_copies_never_enter_the_graph(tmp_path, monkeypatch):
    from indexer.index_codebase import cmd_incremental

    project, data = _project(tmp_path, monkeypatch)
    sim = Sim(project, random.Random(0))
    sim.add_nested_checkout()
    cmd_incremental(quiet=True)
    conn = sqlite3.connect(str(data / "graph" / "graph.db"))
    paths = [r[0] for r in conn.execute("SELECT file_path FROM nodes")]
    conn.close()
    assert paths and not any(".claude" in p for p in paths)


def test_a_pass_is_one_transaction(tmp_path, monkeypatch):
    """A failure half way leaves the graph and the hashes exactly as they were."""
    from indexer.index_codebase import cmd_full_rebuild, cmd_incremental

    project, data = _project(tmp_path, monkeypatch)
    sim = Sim(project, random.Random(5))
    cmd_full_rebuild(quiet=True)
    db_path = str(data / "graph" / "graph.db")
    before = dump(db_path)
    hashes_before = _hashes(db_path)

    sim.modify_function()
    sim.add_file()

    def boom(*_a, **_k):
        raise RuntimeError("simulated failure after the symbols were written")

    monkeypatch.setattr(gg, "_recompute_import_edges", boom)
    with pytest.raises(RuntimeError):
        cmd_incremental(quiet=True)
    assert dump(db_path) == before  # rolled back as one unit
    assert _hashes(db_path) == hashes_before  # and never stamped as indexed

    monkeypatch.undo()
    monkeypatch.chdir(project.resolve())
    cmd_incremental(quiet=True)  # the retry still sees the work to do
    Path(tmp_path / "ref.db").unlink(missing_ok=True)
    generate_graph_sqlite(str(project), str(tmp_path / "ref.db"), full=True)
    assert diff(dump(db_path), dump(str(tmp_path / "ref.db"))) is None


def _hashes(db_path: str) -> dict[str, str]:
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute("SELECT file_path, sha256 FROM file_hashes"))
    finally:
        conn.close()


def test_only_changed_files_are_reparsed(tmp_path, monkeypatch):
    from indexer.index_codebase import cmd_full_rebuild, cmd_incremental

    project, _data = _project(tmp_path, monkeypatch)
    sim = Sim(project, random.Random(3))
    cmd_full_rebuild(quiet=True)

    parsed: list[str] = []
    real = gg._analyze_file

    def spy(fp, root):
        parsed.append(fp)
        return real(fp, root)

    monkeypatch.setattr(gg, "_analyze_file", spy)

    cmd_incremental(quiet=True)
    assert parsed == [], "nothing changed: nothing may be re-parsed"

    victim = sorted(sim.mods)[0]
    sim._set(victim, {**sim.mods[victim], "doc": "edited once"})
    cmd_incremental(quiet=True)
    assert parsed == [f"pkg/{victim}.py"]


def test_hand_written_role_survives_a_resave(tmp_path, monkeypatch):
    """A role someone wrote into a node is not clobbered by re-indexing."""
    from indexer.index_codebase import cmd_full_rebuild, cmd_incremental
    from indexer.sqlite_graph import SQLiteGraph

    project, data = _project(tmp_path, monkeypatch)
    sim = Sim(project, random.Random(4))
    cmd_full_rebuild(quiet=True)
    victim = sorted(sim.mods)[0]
    db = SQLiteGraph(data / "graph" / "graph.db")
    db.update_node_metadata(f"file:pkg/{victim}.py", role="Written by a person.")
    db.close()

    sim._set(victim, {**sim.mods[victim], "doc": "the code's own docstring changed"})
    cmd_incremental(quiet=True)

    db = SQLiteGraph(data / "graph" / "graph.db")
    node = db.get_node(f"file:pkg/{victim}.py")
    other = sorted(sim.mods)[1]
    db.close()
    assert node["role"] == "Written by a person."
    # ... while an untouched generated role follows the code.
    sim._set(other, {**sim.mods[other], "doc": "fresh words"})
    cmd_incremental(quiet=True)
    db = SQLiteGraph(data / "graph" / "graph.db")
    assert "fresh words" in db.get_node(f"file:pkg/{other}.py")["role"]
    db.close()


# ----------------------------------------------------- mutation self-check


class TestTheOracleHasTeeth:
    """Break the cross-file recompute on purpose; the oracle must notice."""

    def _caught_within(self, tmp_path, monkeypatch, mutant, seeds=range(1, 9)) -> bool:
        for seed in seeds:
            sub = tmp_path / f"s{seed}"
            sub.mkdir()
            if run_sequence(seed, 30, sub, monkeypatch, mutant=mutant) is not None:
                return True
        return False

    def test_dropping_call_edge_recompute_for_unchanged_callers_is_caught(
        self, tmp_path, monkeypatch
    ):
        real = gg._recompute_call_edges

        def only_fresh(conn, fresh_file_ids, affected_names):
            return real(conn, fresh_file_ids, set())  # forgets unchanged callers

        assert self._caught_within(
            tmp_path, monkeypatch, {"_recompute_call_edges": only_fresh}
        )

    def test_dropping_import_edge_recompute_on_structural_change_is_caught(
        self, tmp_path, monkeypatch
    ):
        real = gg._recompute_import_edges

        def never_for_unchanged_files(conn, root, sources, have_node):
            # Re-resolves only files that were re-parsed: the original,
            # content-only behaviour, blind to files added or removed.
            fresh = [s for s in sources if _changed_since_last_pass(root, s)]
            return real(conn, root, fresh, have_node)

        assert self._caught_within(
            tmp_path,
            monkeypatch,
            {"_recompute_import_edges": never_for_unchanged_files},
        )


def _changed_since_last_pass(root: str, rel: str) -> bool:
    """True if ``rel``'s content differs from its stored hash (test helper)."""
    from mcp_server.paths import get_data_dir

    stored = _hashes(str(get_data_dir() / "graph" / "graph.db")).get(rel)
    return stored != gg._file_sha256(str(Path(root) / rel))
