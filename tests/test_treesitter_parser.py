"""
Tests for the tree-sitter multi-language parser.

Covers: TypeScript, Go, Rust parsing including symbols, imports,
docstrings, visibility, and get_symbol_source.
"""

import os
import pytest
import sys

# Ensure indexer is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from indexer.treesitter_parser import (
    parse_file,
    get_language,
    get_symbol_source,
    ParsedFile,
)

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


# ---------------------------------------------------------------------------
# Extension mapping
# ---------------------------------------------------------------------------


class TestGetLanguage:
    def test_typescript(self):
        assert get_language(".ts") == "typescript"

    def test_tsx(self):
        assert get_language(".tsx") == "tsx"

    def test_go(self):
        assert get_language(".go") == "go"

    def test_rust(self):
        assert get_language(".rs") == "rust"

    def test_python_unsupported(self):
        assert get_language(".py") is None

    def test_unknown(self):
        assert get_language(".xyzabc") is None


# ---------------------------------------------------------------------------
# TypeScript parsing
# ---------------------------------------------------------------------------


class TestTypeScriptParsing:
    @pytest.fixture
    def parsed(self) -> ParsedFile:
        return parse_file(os.path.join(FIXTURES_DIR, "sample.ts"), "typescript")

    def test_module_docstring(self, parsed: ParsedFile):
        assert parsed.module_docstring is not None
        assert (
            "Sample TypeScript module" in parsed.module_docstring
            or parsed.module_docstring.startswith("/**")
        )

    def test_symbol_count(self, parsed: ParsedFile):
        # greet, _privateHelper, calculateScore, UserService, AppConfig
        assert len(parsed.symbols) == 8

    def test_function_greet(self, parsed: ParsedFile):
        greet = next(s for s in parsed.symbols if s.name == "greet")
        assert greet.kind == "function"
        assert greet.is_public is True
        assert greet.docstring is not None
        assert "Greeting helper" in greet.docstring

    def test_private_function(self, parsed: ParsedFile):
        helper = next(s for s in parsed.symbols if s.name == "_privateHelper")
        assert helper.is_public is False

    def test_class_with_methods(self, parsed: ParsedFile):
        svc = next(s for s in parsed.symbols if s.name == "UserService")
        assert svc.kind == "class"
        assert "getName" in svc.methods
        assert "updateEmail" in svc.methods
        assert svc.docstring is not None
        assert "user in the system" in svc.docstring

    def test_interface(self, parsed: ParsedFile):
        config = next(s for s in parsed.symbols if s.name == "AppConfig")
        assert config.kind == "interface"
        assert config.docstring is not None
        assert "Configuration options" in config.docstring

    def test_imports(self, parsed: ParsedFile):
        modules = [i.module for i in parsed.imports]
        assert "events" in modules
        assert "./config" in modules

    def test_line_numbers(self, parsed: ParsedFile):
        greet = next(s for s in parsed.symbols if s.name == "greet")
        assert greet.start_line == 10
        assert greet.end_line == 12


# ---------------------------------------------------------------------------
# Go parsing
# ---------------------------------------------------------------------------


class TestGoParsing:
    @pytest.fixture
    def parsed(self) -> ParsedFile:
        return parse_file(os.path.join(FIXTURES_DIR, "sample.go"), "go")

    def test_module_docstring(self, parsed: ParsedFile):
        assert parsed.module_docstring is not None
        assert "Package sample" in parsed.module_docstring

    def test_exported_function(self, parsed: ParsedFile):
        greet = next(s for s in parsed.symbols if s.name == "Greet")
        assert greet.kind == "function"
        assert greet.is_public is True
        assert greet.docstring is not None
        assert "greeting message" in greet.docstring

    def test_unexported_function(self, parsed: ParsedFile):
        helper = next(s for s in parsed.symbols if s.name == "helper")
        assert helper.is_public is False

    def test_method(self, parsed: ParsedFile):
        get_name = next(s for s in parsed.symbols if s.name == "GetName")
        assert get_name.kind == "method"
        assert get_name.is_public is True
        assert "display name" in (get_name.docstring or "")

    def test_unexported_method(self, parsed: ParsedFile):
        m = next(s for s in parsed.symbols if s.name == "unexportedMethod")
        assert m.is_public is False

    def test_struct(self, parsed: ParsedFile):
        svc = next(s for s in parsed.symbols if s.name == "UserService")
        assert svc.kind == "struct"
        assert svc.is_public is True

    def test_interface(self, parsed: ParsedFile):
        handler = next(s for s in parsed.symbols if s.name == "Handler")
        assert handler.kind == "interface"

    def test_imports(self, parsed: ParsedFile):
        modules = [i.module for i in parsed.imports]
        assert "fmt" in modules
        assert "net/http" in modules


# ---------------------------------------------------------------------------
# Rust parsing
# ---------------------------------------------------------------------------


class TestRustParsing:
    @pytest.fixture
    def parsed(self) -> ParsedFile:
        return parse_file(os.path.join(FIXTURES_DIR, "sample.rs"), "rust")

    def test_module_docstring(self, parsed: ParsedFile):
        assert parsed.module_docstring is not None
        assert "Sample Rust module" in parsed.module_docstring

    def test_pub_function(self, parsed: ParsedFile):
        greet = next(s for s in parsed.symbols if s.name == "greet")
        assert greet.kind == "function"
        assert greet.is_public is True
        assert greet.docstring is not None
        assert "Greets a user" in greet.docstring

    def test_private_function(self, parsed: ParsedFile):
        helper = next(s for s in parsed.symbols if s.name == "_private_helper")
        assert helper.is_public is False

    def test_struct(self, parsed: ParsedFile):
        user = next(s for s in parsed.symbols if s.name == "User")
        assert user.kind == "struct"
        assert user.is_public is True
        assert "user in the system" in (user.docstring or "")

    def test_enum(self, parsed: ParsedFile):
        role = next(s for s in parsed.symbols if s.name == "Role")
        assert role.kind == "enum"
        assert role.is_public is True

    def test_trait(self, parsed: ParsedFile):
        disp = next(s for s in parsed.symbols if s.name == "Displayable")
        assert disp.kind == "trait"
        assert disp.is_public is True

    def test_no_impl_functions_as_standalone(self, parsed: ParsedFile):
        """Functions inside impl blocks should not appear as standalone functions."""
        names = [s.name for s in parsed.symbols if s.kind == "function"]
        assert "display" not in names

    def test_imports(self, parsed: ParsedFile):
        modules = [i.module for i in parsed.imports]
        assert "std::collections::HashMap" in modules
        assert "std::fmt" in modules


# ---------------------------------------------------------------------------
# get_symbol_source
# ---------------------------------------------------------------------------


class TestGetSymbolSource:
    def test_found(self):
        result = get_symbol_source(os.path.join(FIXTURES_DIR, "sample.go"), "Greet")
        assert result["found"] is True
        assert result["kind"] == "function"
        assert "fmt.Sprintf" in result["source"]

    def test_not_found(self):
        result = get_symbol_source(
            os.path.join(FIXTURES_DIR, "sample.go"), "NonExistent"
        )
        assert result["found"] is False
        assert "available_symbols" in result

    def test_file_not_found(self):
        result = get_symbol_source("/no/such/file.ts", "foo")
        assert result["found"] is False
        assert "not found" in result["error"].lower()

    def test_unsupported_extension(self):
        result = get_symbol_source("/some/file.java", "foo")
        assert result["found"] is False


class TestUtf8Bom:
    """Windows editors and PowerShell 5.1 save UTF-8 with a byte-order mark.
    It must not become part of the first symbol's text."""

    _SRC = "export function hello(name: string) { return name; }\n"

    def _bom_file(self, tmp_path):
        path = tmp_path / "bom.ts"
        path.write_bytes(b"\xef\xbb\xbf" + self._SRC.encode("utf-8"))
        return str(path)

    def test_signature_has_no_bom(self, tmp_path):
        (sym,) = parse_file(self._bom_file(tmp_path)).symbols
        assert sym.signature_line == self._SRC.strip()

    def test_symbol_source_has_no_bom(self, tmp_path):
        result = get_symbol_source(self._bom_file(tmp_path), "hello")
        assert result["found"] is True
        assert not result["source"].startswith("\ufeff")


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_file_not_found(self):
        with pytest.raises(FileNotFoundError):
            parse_file("/no/such/file.ts", "typescript")

    def test_unsupported_language(self):
        with pytest.raises(ValueError):
            parse_file(os.path.join(FIXTURES_DIR, "sample.ts"), "brainfuck")


# ---------------------------------------------------------------------------
# D000124: full chain — real parser -> extract_imports -> resolved alias edge
# ---------------------------------------------------------------------------


class TestAliasImportEdgeEndToEnd:
    """Proves the whole chain with the REAL tree-sitter parser: three files
    importing a module via the tsconfig `@/` alias each produce a dependency
    edge to it. Before the D000124 fix these resolved to nothing, so
    get_impact reported blast_radius:0 for a heavily-imported file."""

    def test_aliased_imports_produce_edges(self, tmp_path):
        from indexer.imports import extract_imports, _load_tsconfig

        (tmp_path / "src").mkdir(parents=True)
        (tmp_path / "src" / "objective-spec.ts").write_text(
            "export type Spec = { id: string };\n"
        )
        for i in range(3):
            (tmp_path / "src" / f"consumer{i}.ts").write_text(
                "import { Spec } from '@/objective-spec';\nexport const c = 1;\n"
            )
        (tmp_path / "tsconfig.json").write_text(
            '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}'
        )
        _load_tsconfig.cache_clear()

        incoming = 0
        for i in range(3):
            imps = extract_imports(
                str(tmp_path / "src" / f"consumer{i}.ts"), str(tmp_path)
            )
            if any("objective-spec" in p for p in imps):
                incoming += 1
        _load_tsconfig.cache_clear()

        assert incoming == 3, (
            f"aliased imports produced {incoming}/3 edges — before the D000124 "
            f"fix this was 0, giving blast_radius:0 for a heavily-imported file"
        )


class TestArrowFunctionSymbols:
    """4.3.1 item 3: ``export const x = () => …`` was invisible to the code map.

    An ``arrow_function`` has no ``name`` field (the name is on the enclosing
    ``variable_declarator``), so such files reported ``key_functions_count: 0``
    and ``query_graph(symbols)`` returned ``[]`` (LH-UX ``run-id.ts``)."""

    SRC = (
        "// header comment\n"
        "export type Brief = { purpose: string };\n"
        "const LIMIT = 1_000;\n"
        "/** Doc for tagOf. */\n"
        "export const tagOf = (root: string): { root: string } => ({ root });\n"
        "export const rootOf = (run: string, tag: unknown): string => {\n"
        "  const inner = () => 1;\n"
        "  return run;\n"
        "};\n"
        "export const viaExpr = function (a: number) { return a; };\n"
        "const _hidden = () => 0;\n"
        "const local = async (x: number) => x;\n"
        "export const { a, b } = { a: 1, b: 2 };\n"
        "export function classic(): void {}\n"
    )

    def _parse(self, tmp_path, name="m.ts", src=None, lang=None):
        f = tmp_path / name
        f.write_text(src or self.SRC)
        return parse_file(str(f), lang)

    def test_const_arrow_and_function_expressions_are_functions(self, tmp_path):
        syms = {s.name: s for s in self._parse(tmp_path).symbols}
        for name in ("tagOf", "rootOf", "viaExpr", "local", "_hidden", "classic"):
            assert name in syms, f"{name} missing: {sorted(syms)}"
            assert syms[name].kind == "function"
        assert "LIMIT" not in syms  # a constant is not a function
        assert "inner" not in syms  # nested helpers stay out, like nested defs

    def test_visibility_follows_export(self, tmp_path):
        syms = {s.name: s for s in self._parse(tmp_path).symbols}
        assert syms["tagOf"].is_public and syms["viaExpr"].is_public
        assert not syms["local"].is_public
        assert not syms["_hidden"].is_public

    def test_lines_signature_and_doc(self, tmp_path):
        syms = {s.name: s for s in self._parse(tmp_path).symbols}
        t = syms["tagOf"]
        assert t.start_line == 5
        assert t.signature_line.startswith("export const tagOf")
        assert t.docstring and "Doc for tagOf" in t.docstring
        r = syms["rootOf"]
        assert (r.start_line, r.end_line) == (6, 9)

    def test_tsx_and_javascript(self, tmp_path):
        tsx = self._parse(
            tmp_path, "c.tsx", "export const Button = () => <div />;\n", "tsx"
        )
        assert [s.name for s in tsx.symbols] == ["Button"]
        js = self._parse(
            tmp_path, "c.js", "export const go = (x) => x;\nconst y = 2;\n"
        )
        assert [(s.name, s.is_public) for s in js.symbols] == [("go", True)]


class TestExtensionfulTsImportsEndToEnd:
    """4.3.1 item 3: imports written with an extension (``'./x.ts'``, Node's
    type-stripping style, or NodeNext's ``'./x.js'`` for a ``.ts`` file)
    resolved to nothing, so get_impact listed no importers."""

    def _project(self, tmp_path):
        shared = tmp_path / "apps" / "server" / "src" / "shared"
        shared.mkdir(parents=True)
        (shared / "run-id.ts").write_text(
            "export const tagOf = (r: string) => ({ r });\n"
            "export const placeOf = (a: string) => a;\n"
        )
        mods = tmp_path / "apps" / "server" / "src" / "modules"
        mods.mkdir()
        (mods / "a.ts").write_text(
            "import { tagOf } from '../shared/run-id.ts';\nexport const a = tagOf;\n"
        )
        (mods / "b.ts").write_text(
            "import { placeOf } from '../shared/run-id.js';\nexport const b = placeOf;\n"
        )
        test = tmp_path / "apps" / "server" / "test"
        test.mkdir()
        (test / "c.test.ts").write_text(
            "import { tagOf } from '../src/shared/run-id.ts';\ntagOf('x');\n"
        )
        return tmp_path

    def test_extract_imports_resolves_ts_and_js_specifiers(self, tmp_path):
        from indexer.imports import extract_imports

        root = self._project(tmp_path)
        target = "apps/server/src/shared/run-id.ts"
        for rel in (
            "apps/server/src/modules/a.ts",
            "apps/server/src/modules/b.ts",
            "apps/server/test/c.test.ts",
        ):
            assert extract_imports(str(root / rel), str(root)) == [target], rel
