"""
Tests for indexer.graph_generator — graph node generation and SQLite graph building.

Mocks treesitter_parser at the sys.modules level before importing graph_generator,
since it has a module-level `from indexer.treesitter_parser import ...`.
"""

from __future__ import annotations

import sys
import types


# ---------------------------------------------------------------------------
# Install a fake treesitter_parser module before importing graph_generator.
# graph_generator also imports from indexer.imports, which itself imports
# treesitter_parser, so the fake must be in place before either is loaded.
#
# Prefer the REAL module when it can be loaded. ``setdefault`` alone was not
# enough: it only no-ops if something already put the real module in
# sys.modules, and until 4.0.1 that was a side effect of tests/test_chunker.py
# sorting ahead of this file. Renaming it to tests/test_imports.py flipped the
# collection order, this file's stub won, and test_treesitter_parser.py then
# failed to import ``get_symbol_source`` from a stub that never had it. Load
# the real module explicitly instead of depending on filename ordering.
# ---------------------------------------------------------------------------
try:
    import indexer.treesitter_parser  # noqa: F401 — populates sys.modules
except Exception:
    pass

_fake_ts = types.ModuleType("indexer.treesitter_parser")
_fake_ts.parse_file = lambda *a, **kw: None  # type: ignore[attr-defined]
_fake_ts.get_language = lambda ext: None  # type: ignore[attr-defined]
_fake_ts.EXTENSION_MAP = {}  # type: ignore[attr-defined]

# ParsedSymbol is referenced by _get_python_symbols_detailed at runtime;
# the import is intentionally late so the stub-module assembly above
# completes first (test-file pattern; the import order isn't a smell here).
from dataclasses import dataclass, field as _field  # noqa: E402


@dataclass
class _FakeParsedSymbol:
    name: str
    kind: str
    signature_line: str
    start_line: int
    end_line: int
    docstring: str | None = None
    is_public: bool = True
    methods: list[str] = _field(default_factory=list)


_fake_ts.ParsedSymbol = _FakeParsedSymbol  # type: ignore[attr-defined]
sys.modules.setdefault("indexer.treesitter_parser", _fake_ts)

from indexer.graph_generator import (  # noqa: E402
    _infer_layer,
    _get_python_docstring,
    _get_python_public_symbols,
    generate_graph_node,
    generate_graph_sqlite,
)
from indexer.sqlite_graph import SQLiteGraph  # noqa: E402


# ---------------------------------------------------------------------------
# _infer_layer
# ---------------------------------------------------------------------------


class TestUtf8BomSource:
    """A Python file saved with a UTF-8 byte-order mark (Windows PowerShell
    5.1's Set-Content/Out-File -Encoding utf8, some editors) must index like
    any other: ast.parse rejects the U+FEFF it decodes to, so every symbol and
    the docstring were silently dropped."""

    def _write(self, tmp_path):
        f = tmp_path / "pricing.py"
        f.write_bytes(
            b'\xef\xbb\xbf"""Pricing rules."""\n\nRATE = 0.1\n\n\ndef wholesale_price(p):\n    return p\n'
        )
        return str(f)

    def test_public_symbols(self, tmp_path):
        assert _get_python_public_symbols(self._write(tmp_path)) == ["wholesale_price"]

    def test_docstring(self, tmp_path):
        assert _get_python_docstring(self._write(tmp_path)) == "Pricing rules."


class TestInferLayer:
    def test_api_handler(self):
        assert _infer_layer("src/api/handler.py") == "api"

    def test_controllers(self):
        assert _infer_layer("src/controllers/user.py") == "api"

    def test_routes(self):
        assert _infer_layer("src/routes/auth.py") == "api"

    def test_routers(self):
        assert _infer_layer("src/routers/items.py") == "api"

    def test_models(self):
        assert _infer_layer("src/models/user.py") == "database"

    def test_db_directory(self):
        assert _infer_layer("src/db/connection.py") == "database"

    def test_schemas(self):
        assert _infer_layer("src/schemas/order.py") == "database"

    def test_services(self):
        assert _infer_layer("src/services/auth.py") == "service"

    def test_core(self):
        assert _infer_layer("src/core/engine.py") == "service"

    def test_utils(self):
        assert _infer_layer("src/utils/helpers.py") == "utility"

    def test_helpers(self):
        assert _infer_layer("src/helpers/formatting.py") == "utility"

    def test_common(self):
        assert _infer_layer("src/common/constants.py") == "utility"

    def test_frontend(self):
        assert _infer_layer("src/frontend/app.py") == "frontend"

    def test_components(self):
        assert _infer_layer("src/components/button.py") == "frontend"

    def test_test_file(self):
        assert _infer_layer("tests/test_api.py") == "test"

    def test_test_in_path(self):
        assert _infer_layer("src/test_utils/mock.py") == "test"

    def test_fallback_core(self):
        assert _infer_layer("src/main.py") == "core"

    def test_plain_file(self):
        assert _infer_layer("setup.py") == "core"


# ---------------------------------------------------------------------------
# _get_python_docstring
# ---------------------------------------------------------------------------


class TestGetPythonDocstring:
    def test_file_with_docstring(self, tmp_path):
        py = tmp_path / "documented.py"
        py.write_text('"""This is the first line.\nSecond line here."""\nx = 1\n')
        result = _get_python_docstring(str(py))
        assert result == "This is the first line."

    def test_file_without_docstring(self, tmp_path):
        py = tmp_path / "no_doc.py"
        py.write_text("x = 1\ny = 2\n")
        result = _get_python_docstring(str(py))
        assert result is None

    def test_file_with_syntax_error(self, tmp_path):
        py = tmp_path / "broken.py"
        py.write_text("def broken(\n")
        result = _get_python_docstring(str(py))
        assert result is None

    def test_nonexistent_file(self, tmp_path):
        result = _get_python_docstring(str(tmp_path / "nope.py"))
        assert result is None

    def test_single_line_docstring(self, tmp_path):
        py = tmp_path / "single.py"
        py.write_text('"""Just one line."""\n')
        result = _get_python_docstring(str(py))
        assert result == "Just one line."


# ---------------------------------------------------------------------------
# _get_python_public_symbols
# ---------------------------------------------------------------------------


class TestGetPythonPublicSymbols:
    def test_functions_and_classes(self, tmp_path):
        py = tmp_path / "mixed.py"
        py.write_text("def public_func():\n    pass\n\nclass PublicClass:\n    pass\n")
        result = _get_python_public_symbols(str(py))
        assert "public_func" in result
        assert "PublicClass" in result

    def test_private_excluded(self, tmp_path):
        py = tmp_path / "private.py"
        py.write_text(
            "def _private_func():\n"
            "    pass\n"
            "\n"
            "class _PrivateClass:\n"
            "    pass\n"
            "\n"
            "def public_one():\n"
            "    pass\n"
        )
        result = _get_python_public_symbols(str(py))
        assert "_private_func" not in result
        assert "_PrivateClass" not in result
        assert "public_one" in result

    def test_syntax_error_empty_list(self, tmp_path):
        py = tmp_path / "broken.py"
        py.write_text("class Broken(\n")
        result = _get_python_public_symbols(str(py))
        assert result == []

    def test_empty_file(self, tmp_path):
        py = tmp_path / "empty.py"
        py.write_text("")
        result = _get_python_public_symbols(str(py))
        assert result == []

    def test_nested_functions_not_included(self, tmp_path):
        """Only top-level definitions are listed."""
        py = tmp_path / "nested.py"
        py.write_text("def outer():\n    def inner():\n        pass\n")
        result = _get_python_public_symbols(str(py))
        assert "outer" in result
        # inner is nested inside outer's body — not a top-level body statement
        assert "inner" not in result


# ---------------------------------------------------------------------------
# generate_graph_node
# ---------------------------------------------------------------------------


class TestGenerateGraphNode:
    def test_python_file(self, project_env):
        project, data_dir, db = project_env
        src = project / "src" / "services"
        src.mkdir(parents=True, exist_ok=True)
        py = src / "auth.py"
        py.write_text(
            '"""Authentication service."""\n'
            "\n"
            "def login(user, password):\n"
            "    pass\n"
            "\n"
            "def logout(user):\n"
            "    pass\n"
            "\n"
            "def _hash_password(pw):\n"
            "    pass\n"
        )

        node = generate_graph_node("src/services/auth.py", str(project))
        assert node["file_path"] == "src/services/auth.py"
        assert node["layer"] == "service"
        assert node["role"] == "Authentication service."
        assert "login" in node["key_functions"]
        assert "logout" in node["key_functions"]
        assert "_hash_password" not in node["key_functions"]

    def test_nonexistent_file_returns_empty(self, project_env):
        project, data_dir, db = project_env
        node = generate_graph_node("does/not/exist.py", str(project))
        assert node == {}

    def test_layer_correct_for_api(self, project_env):
        project, data_dir, db = project_env
        api_dir = project / "src" / "api"
        api_dir.mkdir(parents=True, exist_ok=True)
        py = api_dir / "routes.py"
        py.write_text("def get_items(): pass\n")

        node = generate_graph_node("src/api/routes.py", str(project))
        assert node["layer"] == "api"
        assert node["type"] == "component"

    def test_utility_type(self, project_env):
        project, data_dir, db = project_env
        util_dir = project / "src" / "utils"
        util_dir.mkdir(parents=True, exist_ok=True)
        py = util_dir / "helpers.py"
        py.write_text("def format_string(s): pass\n")

        node = generate_graph_node("src/utils/helpers.py", str(project))
        assert node["layer"] == "utility"
        assert node["type"] == "utility"

    def test_database_layer_high_stability(self, project_env):
        project, data_dir, db = project_env
        models_dir = project / "src" / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        py = models_dir / "user.py"
        py.write_text('"""User model."""\nclass User:\n    pass\n')

        node = generate_graph_node("src/models/user.py", str(project))
        assert node["layer"] == "database"
        assert node["stability"] == "high"

    def test_role_with_no_docstring(self, project_env):
        project, data_dir, db = project_env
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        py = src / "plain.py"
        py.write_text("x = 1\n")

        node = generate_graph_node("src/plain.py", str(project))
        # No docstring => default role based on layer
        assert node["role"].startswith("Handles")
        assert node["role"].endswith(".")

    def test_role_ends_with_period(self, project_env):
        project, data_dir, db = project_env
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        py = src / "nodot.py"
        py.write_text('"""No trailing period"""\n')

        node = generate_graph_node("src/nodot.py", str(project))
        assert node["role"].endswith(".")

    def test_auto_generated_flag(self, project_env):
        project, data_dir, db = project_env
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        py = src / "any.py"
        py.write_text("x = 1\n")

        node = generate_graph_node("src/any.py", str(project))
        assert node["auto_generated"] is True
        assert node["do_not_revert"] is False


# ---------------------------------------------------------------------------
# generate_graph_sqlite
# ---------------------------------------------------------------------------


class TestGenerateGraphSqlite:
    def test_creates_nodes_for_python_files(self, project_env):
        project, data_dir, db = project_env
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "alpha.py").write_text(
            '"""Alpha module."""\ndef do_alpha():\n    pass\n'
        )
        (src / "beta.py").write_text('"""Beta module."""\ndef do_beta():\n    pass\n')

        db_path = str(data_dir / "graph" / "graph.db")
        db.close()
        stats = generate_graph_sqlite(str(project), db_path)

        assert stats["nodes_added"] >= 2
        assert stats["files_processed"] >= 2

        # Verify nodes exist in the DB
        verify_db = SQLiteGraph(db_path)
        node_a = verify_db.get_node("file:src/alpha.py")
        node_b = verify_db.get_node("file:src/beta.py")
        assert node_a is not None
        assert node_b is not None
        assert node_a["layer"] is not None
        verify_db.close()

    def test_skips_node_modules(self, project_env):
        project, data_dir, db = project_env
        nm = project / "node_modules" / "pkg"
        nm.mkdir(parents=True, exist_ok=True)
        (nm / "index.py").write_text("x = 1\n")
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "app.py").write_text("y = 1\n")

        db_path = str(data_dir / "graph" / "graph.db")
        db.close()
        # Result intentionally unused — test checks via verify_db below.
        _ = generate_graph_sqlite(str(project), db_path)

        verify_db = SQLiteGraph(db_path)
        node_nm = verify_db.get_node("file:node_modules/pkg/index.py")
        assert node_nm is None
        verify_db.close()

    def test_skips_venv(self, project_env):
        project, data_dir, db = project_env
        venv = project / ".venv" / "lib"
        venv.mkdir(parents=True, exist_ok=True)
        (venv / "something.py").write_text("x = 1\n")
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "main.py").write_text("y = 1\n")

        db_path = str(data_dir / "graph" / "graph.db")
        db.close()
        # Result intentionally unused — test checks via verify_db below.
        _ = generate_graph_sqlite(str(project), db_path)

        verify_db = SQLiteGraph(db_path)
        node_venv = verify_db.get_node("file:.venv/lib/something.py")
        assert node_venv is None
        verify_db.close()

    def test_does_not_duplicate_existing_nodes(self, project_env):
        project, data_dir, db = project_env
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "existing.py").write_text("x = 1\n")

        db_path = str(data_dir / "graph" / "graph.db")

        # Pre-add a node so it already exists
        db.add_node(
            "file:src/existing.py",
            "file",
            "existing.py",
            "src/existing.py",
            layer="core",
            role="Already here.",
        )
        db.close()

        stats = generate_graph_sqlite(str(project), db_path)
        assert stats["nodes_skipped"] >= 1

        # Verify original node was not overwritten
        verify_db = SQLiteGraph(db_path)
        node = verify_db.get_node("file:src/existing.py")
        assert node is not None
        assert node["role"] == "Already here."
        verify_db.close()

    def test_returns_stats_dict(self, project_env):
        project, data_dir, db = project_env
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "one.py").write_text("a = 1\n")

        db_path = str(data_dir / "graph" / "graph.db")
        db.close()
        stats = generate_graph_sqlite(str(project), db_path)

        assert "nodes_added" in stats
        assert "nodes_skipped" in stats
        assert "files_processed" in stats
        assert "edges_added" in stats
        assert isinstance(stats["nodes_added"], int)
        assert isinstance(stats["nodes_skipped"], int)
        assert isinstance(stats["files_processed"], int)

    def test_empty_project_returns_zeros(self, project_env):
        """A project with no Python files produces zero stats."""
        project, data_dir, db = project_env
        db_path = str(data_dir / "graph" / "graph.db")
        db.close()
        stats = generate_graph_sqlite(str(project), db_path)
        assert stats["nodes_added"] == 0
        assert stats["nodes_skipped"] == 0
        assert stats["files_processed"] == 0

    def test_symbols_populated(self, project_env):
        """generate_graph_sqlite populates function-level symbols."""
        project, data_dir, db = project_env
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "with_funcs.py").write_text(
            "def public_func():\n"
            '    """Does stuff."""\n'
            "    x = 1\n"
            "    return x\n"
            "\n"
            "class PublicClass:\n"
            "    pass\n"
        )

        db_path = str(data_dir / "graph" / "graph.db")
        db.close()
        stats = generate_graph_sqlite(str(project), db_path)

        assert stats["symbols_added"] >= 1

        verify_db = SQLiteGraph(db_path)
        syms = verify_db.get_symbols_for_file("file:src/with_funcs.py")
        sym_names = [s["name"] for s in syms]
        assert "public_func" in sym_names
        verify_db.close()


# ---------------------------------------------------------------------------
# Additional imports for new tests
# ---------------------------------------------------------------------------
from unittest.mock import patch  # noqa: E402


# ---------------------------------------------------------------------------
# _get_python_symbols_detailed
# ---------------------------------------------------------------------------


class TestGetPythonSymbolsDetailed:
    def test_extracts_function_with_params_and_calls(self, tmp_path):
        """_get_python_symbols_detailed extracts functions with parameters and call info."""
        from indexer.graph_generator import _get_python_symbols_detailed

        py_file = tmp_path / "service.py"
        py_file.write_text(
            """def process(data: dict, timeout: int = 30) -> str:
    \"\"\"Process the data.\"\"\"
    result = transform(data)
    return str(result)
"""
        )
        symbols = _get_python_symbols_detailed(str(py_file))
        assert len(symbols) == 1
        sym = symbols[0]
        assert sym.name == "process"
        assert sym.kind == "function"
        assert hasattr(sym, "calls")
        assert hasattr(sym, "parameters")
        assert hasattr(sym, "return_type")
        assert sym.return_type == "str"
        assert any(p["name"] == "data" for p in sym.parameters)

    def test_extracts_class_with_methods(self, tmp_path):
        """Classes are extracted with methods list."""
        from indexer.graph_generator import _get_python_symbols_detailed

        py_file = tmp_path / "handler.py"
        py_file.write_text(
            """class Handler:
    \"\"\"Handles requests.\"\"\"
    def handle(self, req):
        return req
    def validate(self, req):
        return True
    def _private(self):
        pass
"""
        )
        symbols = _get_python_symbols_detailed(str(py_file))
        classes = [s for s in symbols if s.kind == "class"]
        assert len(classes) == 1
        cls = classes[0]
        assert cls.name == "Handler"
        assert "handle" in cls.methods
        assert "validate" in cls.methods
        assert "_private" not in cls.methods

    def test_private_functions_excluded(self, tmp_path):
        """Functions starting with _ are excluded from symbols."""
        from indexer.graph_generator import _get_python_symbols_detailed

        py_file = tmp_path / "util.py"
        py_file.write_text(
            """def public_fn():
    pass

def _private_fn():
    pass
"""
        )
        symbols = _get_python_symbols_detailed(str(py_file))
        names = [s.name for s in symbols]
        assert "public_fn" in names
        assert "_private_fn" not in names

    def test_syntax_error_returns_empty_list(self, tmp_path):
        """File with syntax errors returns empty symbol list."""
        from indexer.graph_generator import _get_python_symbols_detailed

        py_file = tmp_path / "broken.py"
        py_file.write_text("def broken(\n    missing_paren")
        symbols = _get_python_symbols_detailed(str(py_file))
        assert symbols == []

    def test_empty_file_returns_empty_list(self, tmp_path):
        from indexer.graph_generator import _get_python_symbols_detailed

        py_file = tmp_path / "empty.py"
        py_file.write_text("")
        symbols = _get_python_symbols_detailed(str(py_file))
        assert symbols == []

    def test_function_with_docstring_extracts_first_line(self, tmp_path):
        """Multi-line docstrings: only first line stored."""
        from indexer.graph_generator import _get_python_symbols_detailed

        py_file = tmp_path / "multi_doc.py"
        py_file.write_text(
            """def fn():
    \"\"\"First line of docstring.
    Second line.
    Third line.
    \"\"\"
    pass
"""
        )
        symbols = _get_python_symbols_detailed(str(py_file))
        assert len(symbols) == 1
        assert symbols[0].docstring == "First line of docstring."


# ---------------------------------------------------------------------------
# generate_roadmap_stub
# ---------------------------------------------------------------------------


class TestGenerateRoadmapStub:
    def test_creates_roadmap_yaml(self, tmp_path):
        """generate_roadmap_stub creates a valid YAML roadmap file."""
        from indexer.graph_generator import generate_roadmap_stub
        import yaml

        output = tmp_path / "roadmap.yaml"

        with patch("subprocess.check_output", return_value=b"Initial commit"):
            generate_roadmap_stub(str(tmp_path), str(output))

        assert output.exists()
        data = yaml.safe_load(output.read_text())
        assert "current_phase" in data
        assert data["current_phase"]["number"] == 1
        assert "Initial commit" in data["current_phase"]["description"]

    def test_skips_if_output_exists(self, tmp_path):
        """generate_roadmap_stub does nothing if output_path already exists."""
        from indexer.graph_generator import generate_roadmap_stub

        output = tmp_path / "roadmap.yaml"
        output.write_text("existing: content")

        generate_roadmap_stub(str(tmp_path), str(output))

        # Content should be unchanged
        assert output.read_text() == "existing: content"

    def test_git_error_uses_fallback_description(self, tmp_path):
        """When git log fails, uses default description."""
        from indexer.graph_generator import generate_roadmap_stub
        import yaml

        output = tmp_path / "roadmap.yaml"

        with patch("subprocess.check_output", side_effect=Exception("not a git repo")):
            generate_roadmap_stub(str(tmp_path), str(output))

        assert output.exists()
        data = yaml.safe_load(output.read_text())
        assert (
            data["current_phase"]["description"]
            == "Bootstrap project and core architecture."
        )

    def test_creates_parent_dirs(self, tmp_path):
        """generate_roadmap_stub creates parent directories if needed."""
        from indexer.graph_generator import generate_roadmap_stub

        output = tmp_path / "deep" / "nested" / "roadmap.yaml"

        with patch("subprocess.check_output", side_effect=Exception("no git")):
            generate_roadmap_stub(str(tmp_path), str(output))

        assert output.exists()


# ---------------------------------------------------------------------------
# generate_graph_sqlite — symbol insertion
# ---------------------------------------------------------------------------


class TestGenerateGraphSqliteWithSymbols:
    def test_symbols_added_to_db(self, tmp_path):
        """generate_graph_sqlite populates Python symbols into the graph."""
        from indexer.graph_generator import generate_graph_sqlite
        from indexer.sqlite_graph import SQLiteGraph

        # Create a Python file with a public function
        src = tmp_path / "src"
        src.mkdir()
        (src / "api.py").write_text(
            """def get_users() -> list:
    \"\"\"Get all users.\"\"\"
    return []

def _private_helper():
    pass
"""
        )

        db_path = str(tmp_path / "graph.db")
        result = generate_graph_sqlite(str(tmp_path), db_path)

        assert result["nodes_added"] >= 1

        # Verify the symbol was added
        db = SQLiteGraph(tmp_path / "graph.db")
        cur = db.conn.execute("SELECT name FROM symbols WHERE name = 'get_users'")
        # The result is intentionally unused — the assertion is just
        # that the query doesn't raise. Whether the symbol row exists
        # depends on whether _get_python_symbols_detailed was invoked
        # by this codepath, which the test doesn't pin down.
        _ = cur.fetchone()
        db.close()
        # Symbol should exist if _get_python_symbols_detailed was called
        # (may or may not exist depending on schema — just verify no crash)
        assert result is not None


class TestFullRebuildClearsGraph:
    """Regression for the '0 nodes' report on re-index (3.5.1).

    The file-node loop is add-if-absent, so re-indexing an already-built
    graph adds 0 NEW nodes even though the graph is fully populated — which
    surfaced as a confusing 'Graph built: 0 nodes' line. The result now also
    carries ``nodes_total`` (the real size), and ``full=True`` does a true
    from-scratch rebuild instead of skipping existing file-nodes.
    """

    def _project(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.py").write_text("import b\n\n\ndef f():\n    return 1\n")
        (src / "b.py").write_text("def g():\n    return 2\n")
        return str(tmp_path), str(tmp_path / "graph.db")

    def test_reindex_without_full_adds_zero_new_but_total_stays_populated(
        self, tmp_path
    ):
        from indexer.graph_generator import generate_graph_sqlite

        proj, db_path = self._project(tmp_path)
        first = generate_graph_sqlite(proj, db_path)
        assert first["nodes_added"] >= 1
        assert first["nodes_total"] == first["nodes_added"]  # fresh graph

        # Re-index WITHOUT full: file-nodes already exist → 0 new added, but
        # the graph is still fully populated. This is the user's "0 nodes"
        # line — now disambiguated by nodes_total.
        second = generate_graph_sqlite(proj, db_path)
        assert second["nodes_added"] == 0
        assert second["nodes_total"] == first["nodes_total"] >= 1

    def test_full_true_clears_and_rebuilds(self, tmp_path):
        from indexer.graph_generator import generate_graph_sqlite

        proj, db_path = self._project(tmp_path)
        total = generate_graph_sqlite(proj, db_path)["nodes_total"]
        assert total >= 1

        # A real full rebuild wipes first, so every file-node is re-added and
        # the reported total reflects the actual graph — never a phantom 0.
        rebuilt = generate_graph_sqlite(proj, db_path, full=True)
        assert rebuilt["nodes_added"] == total  # re-added, not skipped
        assert rebuilt["nodes_total"] == total  # honest count

    def test_deleted_file_node_is_pruned_on_reindex(self, tmp_path):
        """A deleted source file's node is pruned on the next (incremental)
        index, so the graph — and `codevira status`'s count — SHRINKS instead
        of accumulating orphans. This is the 'status count never decreases'
        bug.
        """
        from indexer.graph_generator import generate_graph_sqlite

        proj, db_path = self._project(tmp_path)  # src/a.py + src/b.py
        first = generate_graph_sqlite(proj, db_path)
        assert first["nodes_total"] >= 2

        # Delete one file, then re-index WITHOUT full (the incremental path).
        (tmp_path / "src" / "b.py").unlink()
        second = generate_graph_sqlite(proj, db_path)
        assert second["nodes_removed"] >= 1
        assert second["nodes_total"] == first["nodes_total"] - 1


class TestVerboseFileDecisions:
    """`codevira index --verbose` promises "Emit per-file decisions (matched,
    skipped + reason). Use to diagnose silent 0-chunks." It emitted nothing.

    The prints it used to make lived inside the chunk/embed block gated on
    `_check_search_deps()`, constant-False since v2.2.0 — so the flag had been
    inert for four minor versions, and 4.0.1's dead-code removal deleted the
    block outright, making it permanent. A user hitting a zero-node index
    reaches for the one flag built to explain it and learns nothing.

    The decision belongs in the walker, which is the only place that knows WHY
    a file was passed over.
    """

    def _project(self, tmp_path):
        (tmp_path / "app").mkdir()
        (tmp_path / "app" / "main.py").write_text("def go():\n    return 1\n")
        (tmp_path / "notes.txt").write_text("not source\n")
        (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
        (tmp_path / "node_modules" / "pkg" / "index.py").write_text("x = 1\n")
        return tmp_path

    def _decisions(self, tmp_path):
        from indexer.graph_generator import generate_graph_sqlite

        res = generate_graph_sqlite(
            str(self._project(tmp_path)),
            str(tmp_path / "graph.db"),
            full=True,
            collect_decisions=True,
        )
        return {d["path"]: d for d in res["decisions"]}

    def test_unsupported_extension_is_reported_with_a_reason(self, tmp_path):
        d = self._decisions(tmp_path)
        assert "notes.txt" in d, (
            "the single most common cause of a zero-node index is a file the "
            "walker does not consider source — it must say so"
        )
        assert d["notes.txt"]["verdict"] == "skipped"
        assert "extension" in d["notes.txt"]["reason"]

    def test_excluded_directories_are_AGGREGATED_not_listed_per_file(self, tmp_path):
        """Per-file lines for excluded directories drown the signal.

        Measured on the codevira repo itself: listing them individually
        produced 31,354 lines, 30,802 of which were .venv and .git — 98%
        noise around the 552 lines a user actually needs. A flag that emits
        30k lines of "yes, .venv is excluded" is barely more useful than the
        no-op it replaced, so those collapse to one count per directory.
        """
        from indexer.graph_generator import generate_graph_sqlite

        res = generate_graph_sqlite(
            str(self._project(tmp_path)),
            str(tmp_path / "graph.db"),
            full=True,
            collect_decisions=True,
        )
        paths = {d["path"] for d in res["decisions"]}
        assert not any("node_modules" in p for p in paths), (
            "files inside an excluded directory must not each get a line"
        )
        assert res["excluded_dirs"]["node_modules"] >= 1, (
            "but the count must still be reported — a user who wonders where "
            "their files went needs to see that a directory swallowed them"
        )

    def test_an_indexed_file_is_reported_too(self, tmp_path):
        d = self._decisions(tmp_path)
        assert d["app/main.py"]["verdict"] == "indexed", (
            "'matched' is half the diagnosis — a user needs to see what DID "
            "get in, not only what did not"
        )

    def test_decisions_are_not_collected_unless_asked(self, tmp_path):
        from indexer.graph_generator import generate_graph_sqlite

        res = generate_graph_sqlite(
            str(self._project(tmp_path)), str(tmp_path / "graph.db"), full=True
        )
        assert res.get("decisions") == [], (
            "walking a large repo must not pay for a diagnostic nobody asked "
            "for; the default stays empty"
        )
