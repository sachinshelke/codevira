"""``codevira hooks list / install / uninstall`` — P2-6 (rc.5 audit, 2026-05-13).

Pre-fix, ``codevira hooks`` only supported ``install``. Removing hooks meant
deleting files in ``~/.claude/hooks/`` AND hand-editing
``~/.claude/settings.json``. These admin subcommands close that gap.

v3.0: ``install`` re-added as a lightweight refresh path. It copies the
bundled ``mcp_server/data/hooks/*.sh`` templates over the user's installed
scripts so codevira upgrades pick up new fast-path checks (engine.disabled
sentinel etc.) without forcing the user to re-run the full ``init`` wizard.

Kept in its own module so additions don't inflate the public surface of
``mcp_server.cli`` (high blast radius).
"""

from __future__ import annotations

from mcp_server._textenc import read_config_text
import json
import shutil
from pathlib import Path

from mcp_server import claude_hook_entries
from mcp_server.storage.atomic import read_text_tolerant

# All five hook events codevira installs. Kept in sync with
# mcp_server/data/hooks/codevira-*.sh templates.
_HOOK_NAMES: tuple[str, ...] = (
    "session_start",
    "user_prompt_submit",
    "pre_tool_use",
    "post_tool_use",
    "stop",
)


def _hook_dir() -> Path:
    return Path.home() / ".claude" / "hooks"


def _settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def _list_exec_form(settings_path: Path) -> int:
    """Windows rows: one per event, from settings.json (there are no scripts)."""
    events = {
        h["args"][-1]
        for h in claude_hook_entries.codevira_hooks_in(settings_path)
        if h.get("args")
    }
    for name, _script, _matcher in _hook_events():
        print(f"    {'✓' if name in events else '✗'} registered    {name}")
    print()
    if not events:
        print("  No codevira hooks installed. Run `codevira hooks install`.")
    elif len(events) < len(_HOOK_NAMES):
        print("  ⚠  Some events are not registered — run `codevira hooks install`.")
    return 0


def _hook_events() -> tuple:
    from mcp_server.setup_wizard import _HOOK_EVENTS

    return _HOOK_EVENTS


def _register_exec_form() -> int:
    from mcp_server.setup_wizard import _execute_hook, _plan_hook_steps

    result = _execute_hook(_plan_hook_steps()[-1], dry_run=False)
    if not result.succeeded:
        print(f"  ✗ {_settings_path()}: {result.error}")
        return 1
    print(f"  ✓ hook registrations {result.action} in {_settings_path()}")
    return 0


def cmd_hooks_list() -> int:
    """Print one row per installed codevira-* hook script.

    Columns: script path, exists?, size (bytes), registered in settings.json?
    """
    print()
    print("  Codevira — Installed Claude Code Hooks")
    print("  " + "─" * 40)

    hooks_dir = _hook_dir()
    settings_path = _settings_path()

    if claude_hook_entries.uses_exec_form():
        return _list_exec_form(settings_path)

    registered: set[str] = set()
    if settings_path.is_file():
        try:
            data = json.loads(read_text_tolerant(settings_path))
            hooks_block = data.get("hooks") or {}
            for event_list in hooks_block.values():
                for entry in event_list or []:
                    for h in entry.get("hooks", []) or []:
                        cmd = h.get("command", "")
                        # cmd looks like "bash /path/to/codevira-<event>.sh"
                        for n in _HOOK_NAMES:
                            if f"codevira-{n}" in cmd:
                                registered.add(n)
        except Exception:
            pass

    any_present = False
    for name in _HOOK_NAMES:
        path = hooks_dir / f"codevira-{name}.sh"
        present = path.is_file()
        any_present = any_present or present
        size = path.stat().st_size if present else 0
        reg = name in registered
        marker_present = "✓" if present else "✗"
        marker_reg = "✓" if reg else "✗"
        print(
            f"    {marker_present} script    {marker_reg} registered    "
            f"{size:>5} B   {path}"
        )

    print()
    if not any_present:
        print("  No codevira hooks installed. Run `codevira hooks install`.")
    elif len(registered) < len(_HOOK_NAMES) and any_present:
        print(
            "  ⚠  Some scripts are present but not registered in "
            "settings.json — run `codevira hooks install` to re-register."
        )
    return 0


def cmd_hooks_install() -> int:
    """Refresh installed Claude Code hook scripts from bundled templates.

    Idempotent: if a script is byte-identical to the bundled version, it's
    skipped. Use this after upgrading codevira to pick up template changes
    (e.g. v3.0's engine.disabled sentinel fast-path) without re-running
    the full ``codevira init`` wizard.

    Does NOT modify ``~/.claude/settings.json`` — settings.json
    registration is owned by the setup wizard. This command only refreshes
    the script files at ``~/.claude/hooks/codevira-*.sh``.
    On Windows there are no script files, so this re-registers the
    settings.json entries instead (that is what goes stale there).
    """
    if claude_hook_entries.uses_exec_form():
        return _register_exec_form()
    hooks_dir = _hook_dir()
    bundled_dir = Path(__file__).resolve().parent / "data" / "hooks"

    print()
    print("  Codevira — Refresh Claude Code Hook Scripts")
    print("  " + "─" * 40)

    if not bundled_dir.is_dir():
        print(f"  ✗ bundled templates missing: {bundled_dir}")
        return 1

    hooks_dir.mkdir(parents=True, exist_ok=True)
    refreshed = 0
    unchanged = 0
    failed = 0
    for name in _HOOK_NAMES:
        source = bundled_dir / f"{name}.sh"
        target = hooks_dir / f"codevira-{name}.sh"
        if not source.is_file():
            print(f"  ✗ {target.name}: bundled template missing")
            failed += 1
            continue
        try:
            if target.is_file() and target.read_bytes() == source.read_bytes():
                unchanged += 1
                continue
            shutil.copy2(source, target)
            mode = target.stat().st_mode
            target.chmod(mode | 0o111)
            print(f"  ✓ refreshed {target.name}")
            refreshed += 1
        except OSError as e:
            print(f"  ✗ {target.name}: {e}")
            failed += 1

    print()
    print(
        f"  Done: {refreshed} refreshed, {unchanged} already up-to-date, "
        f"{failed} failed."
    )
    if refreshed > 0:
        print(
            "  Note: hook scripts are picked up by Claude Code on next "
            "session start — no restart needed for already-running sessions."
        )
    return 0 if failed == 0 else 1


def cmd_hooks_uninstall(*, dry_run: bool = False, yes: bool = False) -> int:
    """Remove every codevira-* hook script and unregister from settings.json.

    Preserves other entries in both ``~/.claude/hooks/`` and
    ``~/.claude/settings.json`` — only codevira-owned content is touched.
    """
    hooks_dir = _hook_dir()
    settings_path = _settings_path()

    targets = [hooks_dir / f"codevira-{n}.sh" for n in _HOOK_NAMES]
    existing = [t for t in targets if t.is_file()]

    print()
    print("  Codevira — Uninstall Claude Code Hooks")
    print("  " + "─" * 40)
    print()
    if not existing and not settings_path.is_file():
        print("  Nothing to remove — no codevira hook scripts found, no settings.json.")
        return 0

    print(f"  Would remove {len(existing)} hook script(s):")
    for t in existing:
        print(f"    • {t}")

    settings_will_change = bool(claude_hook_entries.codevira_hooks_in(settings_path))
    if settings_will_change:
        print(f"    • drop codevira entries from {settings_path}")

    if dry_run:
        print()
        print("  [dry-run] No changes made.")
        return 0

    if not yes:
        from mcp_server._prompts import confirm

        if not confirm("Proceed with uninstall?", default=False):
            print("  Aborted.")
            return 0

    print()
    removed = 0
    for t in existing:
        try:
            t.unlink()
            print(f"  ✓ removed {t.name}")
            removed += 1
        except Exception as exc:
            print(f"  ✗ {t.name}: {exc}")

    if settings_path.is_file() and settings_will_change:
        try:
            data = json.loads(read_config_text(settings_path))
            claude_hook_entries.strip_codevira_hooks(data)
            # v3.0.0 round-3: shared atomic-write helper (was a fixed
            # ``.json.tmp`` suffix — race shape if two unregister
            # commands ran concurrently).
            from mcp_server.storage.atomic import atomic_write_text

            atomic_write_text(settings_path, json.dumps(data, indent=2))
            print(f"  ✓ unregistered codevira from {settings_path.name}")
        except Exception as exc:
            print(f"  ✗ failed to update {settings_path}: {exc}")

    print()
    print(f"  Done: removed {removed} hook script(s).")
    return 0
