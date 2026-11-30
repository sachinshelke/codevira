"""
Tests for mcp_server/server.py -- call_tool dispatch, error handling, and serialization.

Covers:
  - call_tool dispatches known tools correctly (get_roadmap, get_node, search_codebase, add_phase)
  - call_tool returns error dict for unknown tool names
  - call_tool catches exceptions and returns structured error
  - call_tool runs ensure_project_initialized before dispatch
  - crash logger failure does not break dispatch
  - dict result is serialized as JSON in TextContent
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from unittest.mock import patch, MagicMock

import pytest


# ---------------------------------------------------------------------------
# Pre-seed sys.modules with mock mcp package so mcp_server.server can import
# without the real mcp package installed.  This must happen before any
# mcp_server.server import.
# ---------------------------------------------------------------------------

_modules_to_mock = [
    # mcp package (not installed in test env)
    "mcp",
    "mcp.server",
    "mcp.server.stdio",
    "mcp.server.streamable_http_manager",
    "mcp.types",
    # tree-sitter (optional, not installed in test env)
    "tree_sitter_language_pack",
    "tree_sitter",
]

_mock_mods_installed: dict[str, types.ModuleType] = {}
for _mod_name in _modules_to_mock:
    if _mod_name in sys.modules:
        continue
    # Prefer the REAL module when it's importable. The real mcp SDK's Server
    # decorators already pass through (return the original function), so faking
    # is unnecessary — and a fake `mcp.types` with a partial symbol set leaks
    # into the whole pytest session, breaking later `from mcp.types import
    # Resource` in test_decision_replay / test_qa_round_week13. Fake ONLY as a
    # fallback for environments where the real package can't be imported.
    try:
        importlib.import_module(_mod_name)
    except Exception:
        _m = types.ModuleType(_mod_name)
        sys.modules[_mod_name] = _m
        _mock_mods_installed[_mod_name] = _m

# Provide the symbols that server.py expects at module level:
#   from mcp.server import Server
#   from mcp.types import Tool, TextContent
_mock_text_content = type(
    "TextContent",
    (),
    {
        "__init__": lambda self, **kw: self.__dict__.update(kw),
    },
)
_mock_tool = type(
    "Tool",
    (),
    {
        # Class default so server.py's `t.annotations is None` check works on
        # mock Tools constructed without an annotations= kwarg (v3.5.0).
        "annotations": None,
        "__init__": lambda self, **kw: self.__dict__.update(kw),
    },
)
_mock_server_cls = MagicMock()
# The Server("codevira") call returns an object with decorators
_mock_server_instance = MagicMock()
_mock_server_cls.return_value = _mock_server_instance
# Make the decorators pass through (register nothing, return the original function).
# When new @server.<decorator>() handlers are added in mcp_server/server.py
# (e.g., Hero 8 added list_resources + read_resource), they MUST be added
# here too — otherwise the decorator returns a MagicMock that shadows the
# real async function, which breaks any later test that imports the
# module-level handler reference. (Symptom: "ValueError: a coroutine was
# expected, got <MagicMock ...>".)
_mock_server_instance.call_tool.return_value = lambda fn: fn
_mock_server_instance.list_tools.return_value = lambda fn: fn
_mock_server_instance.list_prompts.return_value = lambda fn: fn
_mock_server_instance.get_prompt.return_value = lambda fn: fn
_mock_server_instance.list_resources.return_value = lambda fn: fn
_mock_server_instance.list_resource_templates.return_value = lambda fn: fn
_mock_server_instance.read_resource.return_value = lambda fn: fn

# Hero 8 added @server.list_resources() / @server.read_resource() handlers
# whose bodies do `from mcp.types import Resource` and `from pydantic
# import AnyUrl`. Stub Resource here for parity with Tool / TextContent.
# (When this list grows, the symptom is "ImportError: cannot import name
# X from mcp.types" during test_decision_replay collection.)
_mock_resource = type(
    "Resource",
    (),
    {
        "__init__": lambda self, **kw: self.__dict__.update(kw),
    },
)
# v3.5.0: server.py's list_tools imports ToolAnnotations and tags each Tool
# with readOnlyHint / destructiveHint. Stub it for parity with Tool/Resource.
_mock_tool_annotations = type(
    "ToolAnnotations",
    (),
    {
        "__init__": lambda self, **kw: self.__dict__.update(kw),
    },
)
# CRITICAL: only override symbols on modules we actually stubbed above.
# NEVER mutate a real mcp package that's already installed — doing so
# corrupts mcp.types for the rest of the test session (mocked Tool /
# TextContent / Resource leak into every later test) and breaks tests that
# exercise the real MCP protocol, e.g. tests/test_binding_e2e.py. Mirrors
# the tree_sitter "only stub when not already loaded" guard below.
if "mcp.server" in _mock_mods_installed:
    sys.modules["mcp.server"].Server = _mock_server_cls
if "mcp.types" in _mock_mods_installed:
    sys.modules["mcp.types"].Tool = _mock_tool
    sys.modules["mcp.types"].TextContent = _mock_text_content
    sys.modules["mcp.types"].Resource = _mock_resource
    sys.modules["mcp.types"].ToolAnnotations = _mock_tool_annotations

# tree_sitter_language_pack stub: needs get_language, get_parser.
#
# Only stub when the real module ISN'T already loaded. test_server's tests
# don't actually call into tree-sitter (mcp_server/tools/code_reader uses
# it but test_server tests cover server.py main loop, not code_reader).
# Stubbing the real module's functions globally would corrupt
# test_treesitter_parser.py's tests that run later. Skip the stub when
# the real attributes already exist.
_ts_mod = sys.modules["tree_sitter_language_pack"]
if not hasattr(_ts_mod, "get_language"):
    _ts_mod.get_language = MagicMock(return_value=None)
if not hasattr(_ts_mod, "get_parser"):
    _ts_mod.get_parser = MagicMock(return_value=None)

# tree_sitter stub: needs Node class
_tree_sitter_mod = sys.modules["tree_sitter"]
if not hasattr(_tree_sitter_mod, "Node"):
    _tree_sitter_mod.Node = type("Node", (), {})

# Now we can safely import
from mcp_server.server import call_tool  # noqa: E402


def _run(coro):
    """Run an async coroutine synchronously."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# Dispatch to known tools
# ---------------------------------------------------------------------------


class TestCallToolDispatch:
    def test_dispatch_get_roadmap(self):
        """get_roadmap dispatches correctly with no arguments."""
        sentinel = {"phase": 5, "name": "Test Phase"}
        with (
            patch("mcp_server.server.get_roadmap", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_roadmap", {}))
        mock_fn.assert_called_once()
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert parsed == sentinel

    def test_dispatch_get_node(self):
        """get_node dispatches with the correct file_path argument."""
        sentinel = {"role": "API handler", "layer": "api"}
        with (
            patch("mcp_server.server.get_node", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_node", {"file_path": "src/api.py"}))
        mock_fn.assert_called_once_with("src/api.py", full=False)
        parsed = json.loads(result[0].text)
        assert parsed["role"] == "API handler"

    @pytest.mark.skip(
        reason="v2.2.0: tests deprecated feature (search_codebase / _check_search_deps / graph.db backend)"
    )
    def test_dispatch_search_codebase(self):
        """search_codebase dispatches with query and optional limit."""
        sentinel = {"query": "auth", "matches": []}
        with (
            patch(
                "mcp_server.server.search_codebase", return_value=sentinel
            ) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("search_codebase", {"query": "auth", "limit": 3}))
        mock_fn.assert_called_once_with("auth", top_k=3, include_content=False)
        parsed = json.loads(result[0].text)
        assert parsed["query"] == "auth"

    @pytest.mark.skip(
        reason="v2.2.0: tests deprecated feature (search_codebase / _check_search_deps / graph.db backend)"
    )
    def test_dispatch_search_codebase_default_limit(self):
        """search_codebase uses default limit=5 when not provided."""
        sentinel = {"query": "db", "matches": []}
        with (
            patch(
                "mcp_server.server.search_codebase", return_value=sentinel
            ) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(call_tool("search_codebase", {"query": "db"}))
        mock_fn.assert_called_once_with("db", top_k=5, include_content=False)

    def test_dispatch_add_phase(self):
        """add_phase dispatches with all required and optional arguments."""
        sentinel = {"status": "added", "phase": 20}
        with (
            patch("mcp_server.server.add_phase", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(
                call_tool(
                    "add_phase",
                    {
                        "phase": 20,
                        "name": "Refactor Auth",
                        "description": "Refactor auth module",
                        "priority": "high",
                        "files": ["src/auth.py"],
                        "effort": "~3 hours",
                    },
                )
            )
        mock_fn.assert_called_once_with(
            phase=20,
            name="Refactor Auth",
            description="Refactor auth module",
            priority="high",
            depends_on=None,
            files=["src/auth.py"],
            effort="~3 hours",
        )
        parsed = json.loads(result[0].text)
        assert parsed["status"] == "added"

    def test_dispatch_get_impact(self):
        """get_impact dispatches with file_path."""
        sentinel = {"file": "src/core.py", "blast_radius": 3}
        with (
            patch("mcp_server.server.get_impact", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_impact", {"file_path": "src/core.py"}))
        mock_fn.assert_called_once_with("src/core.py", limit=10, summary_only=False)
        parsed = json.loads(result[0].text)
        assert parsed["blast_radius"] == 3

    def test_dispatch_write_session_log(self):
        """write_session_log dispatches with all required fields."""
        sentinel = {"status": "Session test-abc logged to SQLite Memory."}
        with (
            patch(
                "mcp_server.server.write_session_log", return_value=sentinel
            ) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(
                call_tool(
                    "write_session_log",
                    {
                        "session_id": "test-abc",
                        "task": "Fix bug",
                        "phase": "3",
                        "files_changed": ["a.py"],
                        "decisions": [
                            {
                                "decision": "use retry",
                                "file_path": "a.py",
                                "context": "reliability",
                            }
                        ],
                        "next_steps": ["deploy"],
                    },
                )
            )
        mock_fn.assert_called_once()
        call_kwargs = mock_fn.call_args[1]
        assert call_kwargs["session_id"] == "test-abc"
        assert call_kwargs["task"] == "Fix bug"


# ---------------------------------------------------------------------------
# Unknown tool
# ---------------------------------------------------------------------------


class TestCallToolUnknown:
    def test_unknown_tool_returns_error(self):
        """Calling a nonexistent tool returns an error dict."""
        with patch("mcp_server.auto_init.ensure_project_initialized"):
            result = _run(call_tool("nonexistent_tool", {}))
        parsed = json.loads(result[0].text)
        assert "error" in parsed
        assert "nonexistent_tool" in parsed["error"]

    def test_unknown_tool_still_returns_text_content(self):
        """Even error results are wrapped in TextContent."""
        with patch("mcp_server.auto_init.ensure_project_initialized"):
            result = _run(call_tool("no_such_thing", {"arg": 1}))
        assert len(result) == 1
        assert result[0].type == "text"


# ---------------------------------------------------------------------------
# Exception handling
# ---------------------------------------------------------------------------


class TestCallToolExceptionHandling:
    def test_exception_returns_structured_error(self):
        """When a tool raises an exception, call_tool returns an error dict with tool name."""
        with (
            patch(
                "mcp_server.server.get_roadmap", side_effect=RuntimeError("db locked")
            ),
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_roadmap", {}))
        parsed = json.loads(result[0].text)
        assert "error" in parsed
        assert "db locked" in parsed["error"]
        assert parsed["tool"] == "get_roadmap"

    def test_exception_does_not_crash_server(self):
        """call_tool always returns a list of TextContent, never raises."""
        with (
            patch(
                "mcp_server.server.get_node", side_effect=FileNotFoundError("missing")
            ),
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_node", {"file_path": "nope.py"}))
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert "error" in parsed

    def test_exception_in_tool_with_crash_logger(self):
        """When a tool raises and crash_logger is importable, log_crash is called."""
        with (
            patch("mcp_server.server.get_roadmap", side_effect=ValueError("bad")),
            patch("mcp_server.auto_init.ensure_project_initialized"),
            patch("mcp_server.crash_logger.log_crash") as mock_log,
        ):
            result = _run(call_tool("get_roadmap", {}))
        assert mock_log.called
        parsed = json.loads(result[0].text)
        assert parsed["error"] == "bad"


# ---------------------------------------------------------------------------
# ensure_project_initialized
# ---------------------------------------------------------------------------


class TestCallToolAutoInit:
    def test_ensure_project_initialized_called(self):
        """ensure_project_initialized is called before tool dispatch."""
        with (
            patch("mcp_server.server.get_roadmap", return_value={"ok": True}),
            patch("mcp_server.auto_init.ensure_project_initialized") as mock_init,
        ):
            _run(call_tool("get_roadmap", {}))
        mock_init.assert_called_once()

    def test_auto_init_failure_does_not_block_dispatch(self):
        """If ensure_project_initialized raises, the tool still executes."""
        sentinel = {"phase": 1}
        with (
            patch("mcp_server.server.get_roadmap", return_value=sentinel),
            patch(
                "mcp_server.auto_init.ensure_project_initialized",
                side_effect=RuntimeError("init boom"),
            ),
        ):
            result = _run(call_tool("get_roadmap", {}))
        parsed = json.loads(result[0].text)
        assert parsed == sentinel


# ---------------------------------------------------------------------------
# Crash logger resilience
# ---------------------------------------------------------------------------


class TestCrashLoggerResilience:
    def test_crash_logger_failure_does_not_break_dispatch(self):
        """If crash_logger.log_crash itself fails, the error response still comes through."""
        with (
            patch("mcp_server.server.get_node", side_effect=RuntimeError("boom")),
            patch("mcp_server.auto_init.ensure_project_initialized"),
            patch(
                "mcp_server.crash_logger.log_crash",
                side_effect=Exception("logger broken"),
            ),
        ):
            result = _run(call_tool("get_node", {"file_path": "x.py"}))
        parsed = json.loads(result[0].text)
        assert "error" in parsed
        assert "boom" in parsed["error"]


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


class TestCallToolSerialization:
    def test_dict_result_serialized_as_json(self):
        """Tool returning a dict gets serialized to JSON in TextContent."""
        data = {"key": "value", "nested": {"a": [1, 2, 3]}}
        with (
            patch("mcp_server.server.get_roadmap", return_value=data),
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_roadmap", {}))
        parsed = json.loads(result[0].text)
        assert parsed == data

    def test_result_is_text_content_type(self):
        """Result items have type='text'."""
        with (
            patch("mcp_server.server.get_roadmap", return_value={}),
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_roadmap", {}))
        assert result[0].type == "text"

    def test_result_is_list_of_one_element(self):
        """call_tool always returns a single-element list."""
        with (
            patch("mcp_server.server.get_roadmap", return_value={"a": 1}),
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_roadmap", {}))
        assert len(result) == 1


# ---------------------------------------------------------------------------
# Additional tool dispatch routes
# ---------------------------------------------------------------------------


class TestCallToolAdditionalRoutes:
    """Tests for tool dispatch routes not covered by TestCallToolDispatch."""

    # v2.2.0+: list_nodes dispatch tests removed (tool deleted; use
    # query_graph or get_node instead).

    def test_dispatch_complete_phase(self):
        """complete_phase dispatches with phase_number and key_decisions
        plus v2.1.2 backfill/completed_at/git_ref defaults."""
        sentinel = {"status": "completed", "phase": 5}
        with (
            patch("mcp_server.server.complete_phase", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(
                call_tool(
                    "complete_phase",
                    {
                        "phase_number": 5,
                        "key_decisions": ["Used retry pattern"],
                    },
                )
            )
        mock_fn.assert_called_once_with(
            phase_number=5,
            key_decisions=["Used retry pattern"],
            backfill=False,
            completed_at=None,
            git_ref=None,
        )
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert parsed["status"] == "completed"

    def test_dispatch_update_phase_status(self):
        """update_phase_status dispatches with status and optional blocker."""
        sentinel = {"status": "in_progress"}
        with (
            patch(
                "mcp_server.server.update_phase_status", return_value=sentinel
            ) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("update_phase_status", {"status": "in_progress"}))
        mock_fn.assert_called_once_with(
            status="in_progress", blocker=None, started=None
        )
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert parsed["status"] == "in_progress"

    def test_dispatch_update_phase_status_blocked(self):
        """update_phase_status passes blocker when status=blocked."""
        sentinel = {"status": "blocked"}
        with (
            patch(
                "mcp_server.server.update_phase_status", return_value=sentinel
            ) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(
                call_tool(
                    "update_phase_status",
                    {
                        "status": "blocked",
                        "blocker": "Waiting on API key",
                    },
                )
            )
        mock_fn.assert_called_once_with(
            status="blocked", blocker="Waiting on API key", started=None
        )
        assert len(result) == 1

    # v2.2.0+: get_preferences / get_learned_rules / get_project_maturity
    # dispatch tests removed per surface-cut audit (tools deleted).

    def test_dispatch_get_session_context(self):
        """get_session_context dispatches with no arguments."""
        sentinel = {"roadmap": {}, "rules": []}
        with (
            patch(
                "mcp_server.server.learning_get_session_context", return_value=sentinel
            ) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_session_context", {}))
        mock_fn.assert_called_once()
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert "roadmap" in parsed

    # v2.2.0+: export_graph dispatch tests removed (tool deleted).
    # v2.2.0+: changeset dispatch tests removed (whole feature deleted —
    # never reached real usage per the 2026-05-22 audit).

    def test_dispatch_get_playbook(self):
        """get_playbook dispatches with task_type."""
        sentinel = {"rules": ["Always write tests first"]}
        with (
            patch("mcp_server.server.get_playbook", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_playbook", {"task_type": "add_route"}))
        mock_fn.assert_called_once_with("add_route")
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert "rules" in parsed

    # v2.2.0+: get_decision_confidence dispatch tests removed (tool deleted).

    # v2.2.0+: test_dispatch_refresh_index removed. The tool was
    # deleted in the 2026-05-22 surface-cut audit (chromadb-era; v2.2.0
    # has no semantic index to refresh — refresh_graph is the separate
    # tool callers actually want).

    def test_dispatch_refresh_graph(self):
        """refresh_graph dispatches with file_paths."""
        sentinel = {"generated": 2}
        with (
            patch("mcp_server.server.refresh_graph", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("refresh_graph", {"file_paths": ["new.py"]}))
        mock_fn.assert_called_once_with(file_paths=["new.py"])
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert parsed["generated"] == 2

    def test_dispatch_refresh_graph_no_args(self):
        """refresh_graph dispatches with None when no file_paths provided."""
        sentinel = {"generated": 5}
        with (
            patch("mcp_server.server.refresh_graph", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("refresh_graph", {}))
        mock_fn.assert_called_once_with(file_paths=None)
        assert len(result) == 1

    def test_dispatch_get_history(self):
        """get_history dispatches with file_path (+ v2.1.2 Item 25 since=)."""
        sentinel = {"commits": [{"hash": "abc123"}]}
        with (
            patch("mcp_server.server.get_history", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(call_tool("get_history", {"file_path": "src/core.py"}))
        mock_fn.assert_called_once_with("src/core.py", limit=5, full=False, since=None)
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert parsed["commits"][0]["hash"] == "abc123"

    def test_dispatch_update_next_action(self):
        """update_next_action dispatches with next_action string."""
        sentinel = {"status": "updated"}
        with (
            patch(
                "mcp_server.server.update_next_action", return_value=sentinel
            ) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(
                call_tool("update_next_action", {"next_action": "Deploy to staging"})
            )
        mock_fn.assert_called_once_with("Deploy to staging")
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert parsed["status"] == "updated"

    def test_dispatch_defer_phase(self):
        """defer_phase dispatches with phase_number and reason."""
        sentinel = {"status": "deferred", "phase": 12}
        with (
            patch("mcp_server.server.defer_phase", return_value=sentinel) as mock_fn,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            result = _run(
                call_tool(
                    "defer_phase",
                    {
                        "phase_number": 12,
                        "reason": "Blocked by API redesign",
                    },
                )
            )
        mock_fn.assert_called_once_with(
            phase_number=12, reason="Blocked by API redesign"
        )
        assert len(result) == 1
        parsed = json.loads(result[0].text)
        assert parsed["status"] == "deferred"


# ---------------------------------------------------------------------------
# Missing dispatch coverage (lines 800, 802, 855, 866, 879, 904, 906, 914,
# 937, 943, 948)
# ---------------------------------------------------------------------------


class TestCallToolMissingDispatches:
    # v2.2.0+: test_dispatch_get_full_roadmap removed. The tool was
    # deleted in the 2026-05-22 surface-cut audit — `get_roadmap`
    # covers the 95% case and `get_phase(n)` covers full per-phase
    # detail when needed.

    def test_dispatch_update_phase_status(self):
        sentinel = {"status": "updated"}
        with (
            patch("mcp_server.server.update_phase_status", return_value=sentinel) as m,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(call_tool("update_phase_status", {"status": "in_progress"}))
        m.assert_called_once_with(status="in_progress", blocker=None, started=None)

    def test_dispatch_defer_phase(self):
        sentinel = {"deferred": True}
        with (
            patch("mcp_server.server.defer_phase", return_value=sentinel) as m,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(call_tool("defer_phase", {"phase_number": 3, "reason": "blocked"}))
        m.assert_called_once_with(phase_number=3, reason="blocked")

    def test_dispatch_complete_phase(self):
        sentinel = {"completed": True}
        with (
            patch("mcp_server.server.complete_phase", return_value=sentinel) as m,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(
                call_tool(
                    "complete_phase",
                    {"phase_number": 2, "key_decisions": ["Used REST"]},
                )
            )
        m.assert_called_once_with(
            phase_number=2,
            key_decisions=["Used REST"],
            backfill=False,
            completed_at=None,
            git_ref=None,
        )

    def test_dispatch_get_phase(self):
        sentinel = {"phase": 1, "name": "Setup"}
        with (
            patch("mcp_server.server.get_phase", return_value=sentinel) as m,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(call_tool("get_phase", {"phase_number": 1}))
        m.assert_called_once_with(1)

    def test_dispatch_refresh_graph(self):
        sentinel = {"refreshed": True}
        with (
            patch("mcp_server.server.refresh_graph", return_value=sentinel) as m,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(call_tool("refresh_graph", {"file_paths": ["src/x.py"]}))
        m.assert_called_once_with(file_paths=["src/x.py"])

    def test_dispatch_get_session_context(self):
        sentinel = {"context": {}}
        with (
            patch(
                "mcp_server.server.learning_get_session_context", return_value=sentinel
            ) as m,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(call_tool("get_session_context", {}))
        m.assert_called_once()

    def test_dispatch_query_graph(self):
        sentinel = {"callees": []}
        with (
            patch("mcp_server.server.query_graph_tool", return_value=sentinel) as m,
            patch("mcp_server.auto_init.ensure_project_initialized"),
        ):
            _run(call_tool("query_graph", {"file_path": "src/api.py"}))
        m.assert_called_once_with(
            file_path="src/api.py", symbol=None, query_type="callees"
        )

    # v2.2.0+: analyze_changes / find_hotspots dispatch tests removed
    # (tools deleted per surface-cut audit).


# ---------------------------------------------------------------------------
# main() — lines 968-1045
# ---------------------------------------------------------------------------


class TestServerMain:
    def test_main_runs_background_startup_tasks(self):
        """The startup thread now runs ONLY the git fix-history scan.

        4.0 removed the outcome-analysis call it used to open with: it ran
        against graph.db tables holding 0 rows (guaranteed no-op, ~102ms of
        git fanout per start), and repointing it at outcomes_writer measured
        5.15s — 50x worse. Outcome labels come from the write-time fan-out
        and `codevira observe-git`, neither of which needs a boot-time sweep.
        """
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=MagicMock(),
            ),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
            # Mock the background thread tools
            patch("mcp_server.storage.outcomes_writer.observe_all") as mock_analyze,
            patch(
                "indexer.fix_history.scan_git_log", return_value={"fixes_recorded": 5}
            ) as mock_scan,
            patch("threading.Thread") as mock_thread,
            patch(
                "mcp_server.paths.get_project_root", return_value=MagicMock()
            ) as mock_root,
        ):
            from mcp_server.server import main

            main()

            # Verify the startup-analysis thread was spawned (main also starts
            # the stale-exit watch, which is not what this test is about).
            calls = [
                c
                for c in mock_thread.call_args_list
                if c.kwargs.get("name") != "codevira-stale-exit"
            ]
            assert len(calls) == 1, calls
            target_fn = calls[0].kwargs.get("target") or calls[0].args[0]

            # Execute the thread target directly
            target_fn()

            # The fix-history scan still runs; outcome analysis no longer does.
            mock_scan.assert_called_once_with(mock_root.return_value)
            mock_analyze.assert_not_called()

    def test_main_installs_crash_handler(self):
        with (
            patch("mcp_server.crash_logger.install_global_handler") as mock_handler,
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=MagicMock(),
            ),
            patch("mcp_server.storage.outcomes_writer.observe_all"),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()
        mock_handler.assert_called_once()

    def test_main_crash_handler_exception_does_not_crash(self):
        """If crash handler install fails, main() continues."""
        with (
            patch(
                "mcp_server.crash_logger.install_global_handler",
                side_effect=RuntimeError("boom"),
            ),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=MagicMock(),
            ),
            patch("mcp_server.storage.outcomes_writer.observe_all"),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()  # Must not raise

    def test_main_migration_called_when_needed(self):
        mock_watcher = MagicMock()
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=mock_watcher,
            ),
            patch("mcp_server.storage.outcomes_writer.observe_all"),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch("mcp_server.migrate.detect_migration_needed", return_value=True),
            patch(
                "mcp_server.migrate.migrate_to_centralized",
                return_value={
                    "migrated": True,
                    "files_copied": 5,
                    "new_path": "/tmp/x",
                },
            ) as mock_migrate,
        ):
            from mcp_server.server import main

            main()
        mock_migrate.assert_called_once()

    def test_main_migration_exception_does_not_crash(self):
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=MagicMock(),
            ),
            patch("mcp_server.storage.outcomes_writer.observe_all"),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch(
                "mcp_server.migrate.detect_migration_needed",
                side_effect=RuntimeError("migrate fail"),
            ),
        ):
            from mcp_server.server import main

            main()  # Must not raise

    def test_main_watcher_exception_does_not_crash(self):
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                side_effect=ImportError("watchdog not found"),
            ),
            patch("mcp_server.storage.outcomes_writer.observe_all"),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()  # Must not raise

    def test_main_learning_exception_does_not_crash(self):
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=MagicMock(),
            ),
            patch(
                "mcp_server.storage.outcomes_writer.observe_all",
                side_effect=RuntimeError("learning fail"),
            ),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()  # Must not raise

    def test_main_global_sync_exception_does_not_crash(self):
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=MagicMock(),
            ),
            patch("mcp_server.storage.outcomes_writer.observe_all"),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch(
                "mcp_server.global_sync.import_global_to_project",
                side_effect=RuntimeError("sync fail"),
            ),
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()  # Must not raise

    def test_main_stops_watcher_in_finally(self):
        mock_watcher = MagicMock()
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run"),
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=mock_watcher,
            ),
            patch("mcp_server.storage.outcomes_writer.observe_all"),
            patch("indexer.fix_history.scan_git_log", return_value={}),
            patch("mcp_server.global_sync.import_global_to_project", return_value={}),
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()
        mock_watcher.stop.assert_called_once()

    # v1.8.1 hardening — server.main() refuses $HOME / system dirs.
    # This is the LAST-MILE guard for users who upgrade from v1.8.0 with a
    # leftover rogue project. Without it, even with all upstream guards,
    # `start_background_watcher` would still fire from the rogue config.yaml
    # and walk ~/Library/... — which is the actual production crash mode.
    def test_main_degrades_gracefully_on_home_root(self, tmp_path, monkeypatch, capsys):
        """v3.7.1 fix A: launching from $HOME no longer sys.exit(1)s (the
        client saw that as `initialize: EOF`, killing every codevira tool).
        The server starts in LIMITED MODE and the background watcher — the
        original reason for this guard — still never spins up, because it is
        gated on activation_allowed(), which is False for an unbound root.
        """
        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
        monkeypatch.setattr("mcp_server.paths.get_project_root", lambda: fake_home)

        # The watcher MUST NOT spin up on an unbound root.
        mock_watcher = MagicMock()
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run") as mock_asyncio,
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=mock_watcher,
            ) as mock_start_watcher,
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()  # must NOT raise SystemExit

        # Protective invariant preserved: watcher never started.
        mock_start_watcher.assert_not_called()
        # But the server DID proceed to start (reached the serving loop).
        mock_asyncio.assert_called_once()
        err = capsys.readouterr().err
        assert "$HOME" in err
        assert "LIMITED MODE" in err

    def test_main_degrades_gracefully_on_root_slash(self, monkeypatch, capsys):
        """v3.7.1 fix A: root `/` (the exact cwd Antigravity spawns with) no
        longer crashes the server; it starts in LIMITED MODE with the watcher
        still gated off.
        """
        from pathlib import Path

        monkeypatch.setattr("mcp_server.paths.get_project_root", lambda: Path("/"))

        mock_watcher = MagicMock()
        with (
            patch("mcp_server.crash_logger.install_global_handler"),
            patch("asyncio.run") as mock_asyncio,
            patch(
                "indexer.index_codebase.start_background_watcher",
                return_value=mock_watcher,
            ) as mock_start_watcher,
            patch("mcp_server.migrate.detect_migration_needed", return_value=False),
        ):
            from mcp_server.server import main

            main()  # must NOT raise SystemExit

        mock_start_watcher.assert_not_called()
        mock_asyncio.assert_called_once()
        err = capsys.readouterr().err
        assert "LIMITED MODE" in err


# v2.2.0+: TestUpdateNodeDescriptionContract removed (update_node tool
# deleted per surface-cut audit). The do_not_revert protection mechanism
# now lives exclusively on record_decision(do_not_revert=True), which is
# the recommended decision-level API.


class TestAdvertisedFieldsExist:
    """A tool description is a contract with every agent that reads it.

    Advertising a response field the code never emits is worse than not
    documenting it: an agent will look for the field, not find it, and have
    no way to tell a missing feature from a bug in its own parsing.
    """

    def test_every_conditional_response_field_is_documented(self):
        """Generalises the check below to every field a tool emits only
        SOMETIMES.

        `dnr_soft_expired` got its own test because it was advertised and never
        emitted. `needs_review` then shipped the other way round — emitted by
        get_session_context and mentioned in no description at all — which the
        single-field test could not catch. A field an agent can only discover
        by stumbling over it in a response is undocumented API.
        """
        from mcp_server.server import list_tools

        descriptions = " ".join(t.description or "" for t in _run(list_tools()))
        # Fields emitted conditionally, and the tool whose description must
        # name them. Add a row here whenever a new conditional field ships.
        for field in ("dnr_soft_expired", "needs_review", "review_hint"):
            assert field in descriptions, (
                f"{field!r} is emitted in a response but named in no tool "
                "description — an agent has no way to learn it exists"
            )

    def test_no_tool_description_tells_an_agent_to_call_a_nonexistent_tool(self):
        """A description is an instruction an agent follows literally.

        Twice now a remediation hint has named something uncallable:
        ``mark_outdated`` (the decisions_store function; the tool is
        ``mark_decision_outdated``) and a bare ``supersede`` (the tool is
        ``supersede_decision``). Both read as real tool names to an agent and
        both were invisible to the field test above.

        NEAR-MISS is the test, not "is it a real tool". Descriptions are full of
        legitimate snake_case field names (``since_date``, ``rules_count``,
        ``recency_decay``), so demanding every token be a tool needs a sprawling
        allow-list that rots and then gets deleted. Instead flag only tokens
        whose WORDS are a subset or superset of a real tool's words without
        being that tool — which is exactly the shape of the bug:

            mark_outdated  {mark, outdated} ⊂ {mark, decision, outdated}   FLAG
            since_date     {since, date}    matches no tool                 ok
            recency_decay  {recency, decay} matches no tool                 ok

        Known limit: a BARE one-word verb (``supersede`` for
        ``supersede_decision``) is not caught, because the same word appears
        legitimately as English prose in these descriptions. That case is
        covered by reading, not by this test.
        """
        import re

        from mcp_server.server import list_tools

        tools = _run(list_tools())
        real = {t.name for t in tools}
        real_words = {name: set(name.split("_")) for name in real}
        # Response fields that happen to collide with a tool's word set. The
        # rule cannot tell "field named after the tool that sets it" from
        # "misspelled tool", so these are named once. Keep this list tiny — if
        # it starts growing, the rule is wrong, not the code.
        fields_that_look_like_tools = {"next_action"}  # vs update_next_action

        offenders: dict[str, dict[str, str]] = {}
        for t in tools:
            toks = set(
                re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", t.description or "")
            )
            for tok in toks - real - fields_that_look_like_tools:
                words = set(tok.split("_"))
                for name, nwords in real_words.items():
                    if words < nwords or words > nwords:
                        offenders.setdefault(t.name, {})[tok] = name
        assert not offenders, (
            "tool description(s) name a near-miss of a real tool — an agent "
            f"reading this calls nothing: {offenders}. Use the REGISTERED name."
        )

    def test_dnr_soft_expired_is_not_advertised_unless_emitted(
        self, tmp_path, monkeypatch
    ):
        """v3.2.0 soft-expire: `compute_dnr_soft_expire` computes the status
        on demand, but nothing wires it into the search / list projections.

        This asserts the honest invariant rather than a fixed wording: the
        identifier may appear in a tool description ONLY IF the field is
        really there. Wiring it up later flips both sides together and the
        test keeps passing; re-advertising it without wiring turns it red.
        """
        from mcp_server.server import list_tools

        project = tmp_path / "proj"
        (project / ".codevira").mkdir(parents=True)
        (project / ".codevira" / "config.yaml").write_text(
            "project:\n  name: dnr-probe\n"
        )
        import mcp_server.paths as _paths

        monkeypatch.setattr(_paths, "_project_dir_override", None)
        monkeypatch.chdir(project)

        from mcp_server.storage import decisions_store

        decisions_store.record(decision="lock the wire format", do_not_revert=True)
        hits = decisions_store.search("wire format", limit=5)
        rows = decisions_store.list_all(limit=5)["decisions"]

        emitted: set[str] = set()
        for row in list(hits) + list(rows):
            emitted |= set(row.keys())

        monkeypatch.delenv("CODEVIRA_TOOL_PROFILE", raising=False)
        advertising = [
            t.name
            for t in _run(list_tools())
            if "dnr_soft_expired" in (t.description or "")
        ]

        if "dnr_soft_expired" in emitted:
            assert advertising, (
                "search / list_all emit a 'dnr_soft_expired' field that no "
                "tool description mentions — an agent has no way to learn a "
                "field exists except by stumbling over it in a response."
            )
        else:
            assert not advertising, (
                "tool description(s) "
                f"{advertising} advertise a 'dnr_soft_expired' field, but "
                "neither decisions_store.search nor list_all emits it "
                f"(they return {sorted(emitted)}). Either wire the field into "
                "both projections or stop advertising it."
            )


class TestLeanToolProfile:
    """v3.0.0 (D000018): CODEVIRA_TOOL_PROFILE=lean trims the advertised
    tool surface to the daily-driver set to cut the tools/list token cost.
    """

    def test_lean_is_strict_subset_with_core_kept_admin_hidden(self, monkeypatch):
        from mcp_server.server import list_tools

        monkeypatch.delenv("CODEVIRA_TOOL_PROFILE", raising=False)
        full = {t.name for t in _run(list_tools())}

        monkeypatch.setenv("CODEVIRA_TOOL_PROFILE", "lean")
        lean = {t.name for t in _run(list_tools())}

        assert lean < full, "lean must be a strict subset of the full surface"
        assert len(lean) <= 12
        # Daily-driver tools survive.
        for core in (
            "get_session_context",
            "record_decision",
            "search_decisions",
            "get_impact",
            "complete_phase",
            "update_phase_status",
        ):
            assert core in lean, f"lean profile dropped core tool {core}"
        # Admin / rare tools are hidden.
        for admin in (
            "add_phase",
            "bulk_import_phases",
            "supersede_decision",
            "query_graph",
            "list_tags",
        ):
            assert admin not in lean, f"lean profile leaked admin tool {admin}"

    def test_default_profile_advertises_full_surface(self, monkeypatch):
        from mcp_server.server import list_tools

        monkeypatch.delenv("CODEVIRA_TOOL_PROFILE", raising=False)
        names = {t.name for t in _run(list_tools())}
        # Admin tools are present when no lean profile is set.
        assert "add_phase" in names
        assert "query_graph" in names

    def test_unknown_profile_value_falls_back_to_full(self, monkeypatch):
        from mcp_server.server import list_tools

        monkeypatch.setenv("CODEVIRA_TOOL_PROFILE", "banana")
        names = {t.name for t in _run(list_tools())}
        assert "add_phase" in names  # only the exact value "lean" trims
