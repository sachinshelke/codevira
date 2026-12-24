"""The shape of codevira's entries in ``~/.claude/settings.json``.

One place answers "is this hook ours?" so setup, ``hooks`` admin, ``clean``
and ``uninstall`` cannot disagree. Two shapes exist:

* macOS / Linux: ``{"command": "bash <home>/.claude/hooks/codevira-<e>.sh"}``
* Windows, exec form (no shell, so spaces and backslashes are safe):
  ``{"command": "<codevira.exe>", "args": ["engine", "hook", "<Event>"]}``
"""

from __future__ import annotations

from mcp_server._textenc import read_config_text
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

_EXEC_ARGS = ["engine", "hook"]
_MODULE_ARGS = ["-m", "mcp_server", *_EXEC_ARGS]


def uses_exec_form() -> bool:
    """True where hooks are registered without a shell (Windows)."""
    return sys.platform == "win32"


def build_hook(event: str, cmd_path: str, python_exe: str) -> dict:
    """The exec-form hook object for ``event``.

    ``cmd_path == python_exe`` is ``_resolve_command``'s "no codevira binary
    found" fallback, which runs the module instead.
    """
    prefix = _MODULE_ARGS if cmd_path == python_exe else _EXEC_ARGS
    return {"type": "command", "command": cmd_path, "args": [*prefix, event]}


def is_codevira_hook(hook: object) -> bool:
    """True if ``hook`` (one object of a ``hooks`` list) was written by us."""
    if not isinstance(hook, dict):
        return False
    command = str(hook.get("command") or "")
    if "codevira-" in command:
        return True
    args = hook.get("args")
    if not isinstance(args, list):
        return False
    if args[: len(_MODULE_ARGS)] == _MODULE_ARGS:
        return True
    name = re.split(r"[\\/]", command)[-1].lower()
    return name.startswith("codevira") and args[: len(_EXEC_ARGS)] == _EXEC_ARGS


def _iter_hooks(data: object) -> Iterable[dict]:
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return
    for entries in hooks.values():
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                yield from entry.get("hooks") or []


def codevira_hooks_in(settings_path: Path) -> list[dict]:
    """Our hook objects in ``settings_path``; empty if absent or unreadable."""
    try:
        data = json.loads(read_config_text(settings_path))
    except (OSError, ValueError):
        return []
    return [h for h in _iter_hooks(data) if is_codevira_hook(h)]


def _without_ours(entries: list) -> list:
    """``entries`` minus our hooks; an entry left empty is dropped."""
    kept: list = []
    for entry in entries:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        inner = entry.get("hooks") or []
        others = [h for h in inner if not is_codevira_hook(h)]
        if len(others) == len(inner):
            kept.append(entry)
        elif others:
            kept.append({**entry, "hooks": others})
    return kept


def strip_codevira_hooks(data: dict) -> bool:
    """Remove our hooks from parsed settings, in place. True if changed."""
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in list(hooks):
        if not isinstance(hooks[event], list):
            continue
        kept = _without_ours(hooks[event])
        if kept == hooks[event]:
            continue
        changed = True
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if changed and not hooks:
        del data["hooks"]
    return changed


def apply_exec_form(
    hooks: dict,
    events: Iterable[tuple[str, str | None]],
    cmd_path: str,
    python_exe: str,
) -> bool:
    """Make ``hooks`` hold exactly one up-to-date codevira entry per event.

    Replaces older codevira entries (including the ``bash C:\\...`` form that
    never ran on Windows) and leaves everyone else's hooks alone.
    """
    changed = False
    for event, matcher in events:
        wanted: dict = {"hooks": [build_hook(event, cmd_path, python_exe)]}
        if matcher is not None:
            wanted["matcher"] = matcher
        current = hooks.get(event)
        current = current if isinstance(current, list) else []
        ours = [
            e
            for e in current
            if isinstance(e, dict)
            and any(is_codevira_hook(h) for h in e.get("hooks") or [])
        ]
        if ours == [wanted]:
            continue
        hooks[event] = [wanted, *_without_ours(current)]
        changed = True
    return changed
