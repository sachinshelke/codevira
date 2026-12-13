"""Claude Code hooks on Windows: launched without a shell, never via bash."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_server import claude_hook_entries as entries
from mcp_server import hook_runner

REPO = Path(__file__).resolve().parent.parent
EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]
OLD_BROKEN = r"bash C:\Users\Jane Doe\.claude\hooks\codevira-stop.sh"
FOREIGN = {"type": "command", "command": "my-own-linter"}


# ── the runner ──────────────────────────────────────────────────────────────


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "Jane Doe"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("CODEVIRA_ENGINE", raising=False)
    return home


def _stub_engine(monkeypatch, body):
    from mcp_server.engine.wiring import claude_code_hooks

    monkeypatch.setattr(claude_code_hooks, "handle", body)


def _printing(text, rc):
    def handle(event):
        sys.stdout.write(text)
        return rc

    return handle


@pytest.mark.parametrize("switch", ["env", "file"])
def test_disabled_engine_allows_without_running(home, monkeypatch, capsys, switch):
    _stub_engine(monkeypatch, _printing('{"continue": false}', 2))
    if switch == "env":
        monkeypatch.setenv("CODEVIRA_ENGINE", "0")
    else:
        (home / ".codevira").mkdir()
        (home / ".codevira" / "engine.disabled").write_text("", encoding="utf-8")

    assert hook_runner.run("PreToolUse") == 0
    assert json.loads(capsys.readouterr().out) == {"continue": True}


@pytest.mark.parametrize("output", ["", "usage: codevira [-h]", "Traceback (most"])
def test_non_json_engine_output_never_blocks(home, monkeypatch, capsys, output):
    _stub_engine(monkeypatch, _printing(output, 2))

    assert hook_runner.run("PreToolUse") == 0
    assert json.loads(capsys.readouterr().out) == {"continue": True}


@pytest.mark.parametrize("exc", [RuntimeError("boom"), SystemExit(2)])
def test_engine_crash_never_blocks(home, monkeypatch, capsys, exc):
    def handle(event):
        raise exc

    _stub_engine(monkeypatch, handle)

    assert hook_runner.run("PreToolUse") == 0
    assert json.loads(capsys.readouterr().out) == {"continue": True}


def test_block_verdict_passes_through(home, monkeypatch, capsys):
    _stub_engine(monkeypatch, _printing('{"continue": false}', 2))

    assert hook_runner.run("PreToolUse") == 2
    assert json.loads(capsys.readouterr().out) == {"continue": False}


# ── end to end: the registered command, with no shell ───────────────────────


@pytest.mark.parametrize(
    "prefix",
    [b"", b"\xef\xbb\xbf"],
    ids=["plain", "bom"],  # .NET and PowerShell callers prepend a UTF-8 BOM
)
def test_registered_command_blocks_a_locked_non_ascii_file(tmp_path, prefix):
    """Exactly what Claude Code does with exec form: spawn command + args.

    A payload that starts with a BOM must still be read: unread input means
    "allow", so a BOM would silently let a locked file be edited.
    """
    home = tmp_path / "José Núñez"
    project = tmp_path / "My Projects" / "café app"
    home.mkdir()
    (project / "src").mkdir(parents=True)
    (project / ".codevira").mkdir()
    (project / ".codevira" / "config.yaml").write_text(
        "project:\n  name: cafe\n", encoding="utf-8"
    )
    target = project / "src" / "naïve.py"
    target.write_text("x = 1\n", encoding="utf-8")
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="0")
    env.pop("CODEVIRA_ENGINE", None)
    env["CODEVIRA_HOME"] = str(home / ".codevira")
    seed = (
        "from mcp_server.storage import decisions_store as d\n"
        "d.record(decision='Keep x → 1', file_path='src/na\\u00efve.py', "
        "do_not_revert=True)\n"
    )
    subprocess.run(
        [sys.executable, "-c", seed], cwd=project, env=env, check=True, timeout=90
    )
    hook = entries.build_hook("PreToolUse", sys.executable, sys.executable)
    event = {
        "session_id": "s",
        "cwd": str(project),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(target),
            "old_string": "x = 1",
            "new_string": "x = 2",
        },
    }

    proc = subprocess.run(
        [hook["command"], *hook["args"]],
        cwd=project,
        env=env,
        input=prefix + json.dumps(event, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        timeout=90,
    )

    assert proc.returncode == 2, proc.stderr.decode("utf-8", "replace")
    assert json.loads(proc.stdout.decode("utf-8"))
    assert "Keep x → 1" in proc.stderr.decode("utf-8")


# ── what setup writes ───────────────────────────────────────────────────────


def test_build_hook_uses_exec_form():
    exe = r"C:\Users\Jane Doe\.local\bin\codevira.EXE"
    assert entries.build_hook("Stop", exe, r"C:\py\python.exe") == {
        "type": "command",
        "command": exe,
        "args": ["engine", "hook", "Stop"],
    }
    python = r"C:\py\python.exe"
    assert entries.build_hook("Stop", python, python)["args"] == [
        "-m",
        "mcp_server",
        "engine",
        "hook",
        "Stop",
    ]


@pytest.mark.parametrize(
    "hook, ours",
    [
        ({"command": OLD_BROKEN}, True),
        ({"command": "bash /home/a/.claude/hooks/codevira-stop.sh"}, True),
        ({"command": r"C:\x\codevira.exe", "args": ["engine", "hook", "Stop"]}, True),
        (
            {
                "command": r"C:\x\python.exe",
                "args": ["-m", "mcp_server", "engine", "hook", "Stop"],
            },
            True,
        ),
        (FOREIGN, False),
        ({"command": r"C:\x\codevira.exe", "args": ["index"]}, False),
    ],
)
def test_is_codevira_hook(hook, ours):
    assert entries.is_codevira_hook(hook) is ours


def _run_setup(monkeypatch, exec_form: bool):
    from mcp_server import ide_inject, setup_wizard

    monkeypatch.setattr(entries, "uses_exec_form", lambda: exec_form)
    monkeypatch.setattr(
        ide_inject,
        "_resolve_command",
        lambda: (r"C:\bin dir\codevira.exe", r"C:\py\python.exe"),
    )
    return [
        setup_wizard._execute_hook(step, dry_run=False)
        for step in setup_wizard._plan_hook_steps()
    ]


def _settings(home: Path) -> dict:
    return json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))


def test_setup_writes_exec_form_and_no_scripts(home, monkeypatch):
    results = _run_setup(monkeypatch, exec_form=True)

    assert all(r.succeeded for r in results)
    hooks = _settings(home)["hooks"]
    assert sorted(hooks) == sorted(EVENTS)
    for event in EVENTS:
        [entry] = hooks[event]
        [hook] = entry["hooks"]
        assert hook["command"] == r"C:\bin dir\codevira.exe"
        assert hook["args"] == ["engine", "hook", event]
        assert ("matcher" in entry) == (event in ("PreToolUse", "PostToolUse"))
    assert not list((home / ".claude").glob("hooks/*.sh"))

    assert [r.action for r in _run_setup(monkeypatch, exec_form=True)] == ["no_change"]


def test_setup_replaces_broken_entries_and_keeps_foreign_hooks(home, monkeypatch):
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "model": "opus",
                "hooks": {
                    "Stop": [
                        {"hooks": [{"type": "command", "command": OLD_BROKEN}]},
                        {"hooks": [FOREIGN]},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    _run_setup(monkeypatch, exec_form=True)

    data = _settings(home)
    assert data["model"] == "opus"
    stop = [h for entry in data["hooks"]["Stop"] for h in entry["hooks"]]
    assert FOREIGN in stop
    assert [h for h in stop if entries.is_codevira_hook(h)] == [
        entries.build_hook("Stop", r"C:\bin dir\codevira.exe", r"C:\py\python.exe")
    ]


def test_posix_registration_is_unchanged(home, monkeypatch):
    _run_setup(monkeypatch, exec_form=False)

    script = home / ".claude" / "hooks" / "codevira-stop.sh"
    assert script.is_file()
    [entry] = _settings(home)["hooks"]["Stop"]
    assert entry == {"hooks": [{"type": "command", "command": f"bash {script}"}]}


# ── removal ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("remover", ["hooks_admin", "uninstall"])
def test_removal_takes_exec_form_entries_only(home, monkeypatch, remover):
    _run_setup(monkeypatch, exec_form=True)
    path = home / ".claude" / "settings.json"
    data = _settings(home)
    data["hooks"]["Stop"].append({"hooks": [FOREIGN]})
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    if remover == "hooks_admin":
        from mcp_server.cli_hooks_admin import cmd_hooks_uninstall

        assert cmd_hooks_uninstall(yes=True) == 0
    else:
        from mcp_server.cli_uninstall import _remove_claude_hook_entries

        assert _remove_claude_hook_entries(path)

    assert _settings(home)["hooks"] == {"Stop": [{"hooks": [FOREIGN]}]}


def test_hooks_list_reports_exec_form_as_registered(home, monkeypatch, capsys):
    _run_setup(monkeypatch, exec_form=True)
    from mcp_server.cli_hooks_admin import cmd_hooks_list

    cmd_hooks_list()

    out = capsys.readouterr().out
    assert out.count("✓ registered") == len(EVENTS)
    assert "No codevira hooks installed" not in out


def test_hooks_install_repairs_registrations_on_windows(home, monkeypatch):
    from mcp_server import ide_inject
    from mcp_server.cli_hooks_admin import cmd_hooks_install

    monkeypatch.setattr(entries, "uses_exec_form", lambda: True)
    monkeypatch.setattr(
        ide_inject, "_resolve_command", lambda: (r"C:\b\codevira.exe", "py")
    )

    assert cmd_hooks_install() == 0
    assert sorted(_settings(home)["hooks"]) == sorted(EVENTS)
    assert not list((home / ".claude").glob("hooks/*.sh"))


# ── speed: what a hook is allowed to load ───────────────────────────────────

# The server stack plus asyncio (~50 ms on Windows). A hook is a short
# synchronous process: it needs none of them.
HEAVY = ["asyncio", "mcp", "pydantic", "starlette", "uvicorn"]


@pytest.mark.parametrize("event", EVENTS)
def test_hook_does_not_load_the_server_stack(tmp_path, event):
    # PreToolUse gates every tool call and parses no YAML (~35 ms).
    unwanted = HEAVY + (["yaml"] if event == "PreToolUse" else [])
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    (project / ".codevira").mkdir(parents=True)
    (project / ".codevira" / "config.yaml").write_text(
        "project:\n  name: p\n", encoding="utf-8"
    )
    target = project / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    env["CODEVIRA_HOME"] = str(home / ".codevira")
    env.pop("CODEVIRA_ENGINE", None)
    payload = {"session_id": "s", "cwd": str(project), "hook_event_name": event}
    payload.update(prompt="change x", tool_name="Edit")
    payload["tool_input"] = {
        "file_path": str(target),
        "old_string": "x = 1",
        "new_string": "x = 2",
    }
    code = (
        "import sys\n"
        "from mcp_server import hook_runner\n"
        f"hook_runner.run({event!r})\n"
        f"print('LOADED', sorted(set({unwanted!r}) & set(sys.modules)), file=sys.stderr)\n"
    )

    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project,
        env=env,
        input=json.dumps(payload),
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )

    assert "hook failed" not in proc.stderr
    assert "LOADED []" in proc.stderr, proc.stderr


def test_pin_owner_is_still_the_running_task():
    """The shortcut that avoids importing asyncio must not blind the daemon."""
    import asyncio

    from mcp_server import paths

    async def check():
        return paths._current_owner() == id(asyncio.current_task())

    assert asyncio.run(check())
    assert paths._current_owner() is None
