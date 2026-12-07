"""``codevira engine hook <Event>``: the whole Claude Code hook, in Python.

On macOS and Linux a bash wrapper (``data/hooks/*.sh``) guards the engine. On
Windows Claude Code starts codevira directly (no shell), so this module keeps
the wrapper's promises:

* ``CODEVIRA_ENGINE=0`` or ``~/.codevira/engine.disabled`` turns hooks off;
* a tooling failure never blocks the user's action;
* a real verdict, including exit code 2, is passed through unchanged.

stderr is left connected: it carries the reason shown for a blocked action.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
from pathlib import Path

_ALLOW = '{"continue": true}'


def register_policies() -> None:
    """Register the default policies. Without this every edit is allowed."""
    try:
        from mcp_server.engine import register_default_policies

        register_default_policies()
    except Exception:  # noqa: BLE001 — never let registration break the hook
        pass
    try:
        # Acceptance-test harness policy; inert unless its env var is set.
        from mcp_server.engine.demo_policy import maybe_register

        maybe_register()
    except Exception:  # noqa: BLE001
        pass


def _disabled() -> bool:
    if os.environ.get("CODEVIRA_ENGINE", "1") == "0":
        return True
    try:
        return (Path.home() / ".codevira" / "engine.disabled").is_file()
    except (OSError, RuntimeError):
        return False


def run(event: str) -> int:
    """Run one hook event. Reads stdin, writes the response, returns the code."""
    if _disabled():
        print(_ALLOW)
        return 0

    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured):
            register_policies()
            from mcp_server.engine.wiring import claude_code_hooks

            code = claude_code_hooks.handle(event)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 — fail open
        print(f"codevira: {event} hook failed, allowing: {exc}", file=sys.stderr)
        print(_ALLOW)
        return 0

    response = captured.getvalue().strip()
    if not response.startswith("{"):
        print(_ALLOW)
        return 0
    print(response)
    return code
