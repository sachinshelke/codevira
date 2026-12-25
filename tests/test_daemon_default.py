"""Once the user opted in to the shared daemon, new and re-run setups follow it.

What this file defends
----------------------
* ``daemon_mode_active``: true for an installed launchd agent or a recorded,
  not-reverted ``setup --daemon`` switch; NOT for a daemon that merely runs.
* In daemon mode ``codevira init`` in a NEW project writes the daemon entry
  (header = project root, no stdio entry), and re-running ``init`` or plain
  ``setup`` in a switched project leaves its entry byte-identical.
* ``init --no-daemon`` writes stdio. Inactive mode writes stdio (as before).
* Never downgrade: even with the mode inactive, no stdio writer in
  ``ide_inject`` / ``register_all`` / the stale-entry cleanup replaces or
  removes a daemon-form entry.
* A linked worktree is refused by ``init`` with a pointer to the main project;
  ``setup`` in one writes nothing.
* ``setup --daemon --all-projects`` ends with a count line and is idempotent.

Every test runs under a temp HOME and temp CODEVIRA_HOME; the daemon is never
contacted (``ensure_running`` is stubbed and its calls counted).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_server import daemon_client
from mcp_server import ide_inject as ide
from mcp_server import paths
from mcp_server import setup_daemon as sd

TOKEN = "tok-SECRET-0123456789abcdef"
CMD = "/opt/codevira/bin/codevira"
URL = "http://127.0.0.1:7117/mcp"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t.co")
    _git(path, "config", "user.name", "t")
    (path / "app.py").write_text("def hello():\n    return 1\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    return path.resolve()


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cv = tmp_path / "cvhome"
    (cv / "daemon").mkdir(parents=True)
    (cv / "daemon" / "token").write_text(TOKEN + "\n")
    # A daemon that "happens to be running" must NOT switch the mode on.
    (cv / "daemon" / "daemon.json").write_text(json.dumps({"port": 7117}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CODEVIRA_HOME", str(cv))
    # Per-test LaunchAgents folder: a fake agent from one test must not make
    # the next one look opted in.
    monkeypatch.setenv(
        "CODEVIRA_LAUNCH_AGENTS_DIR", str(home / "Library" / "LaunchAgents")
    )
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CODEVIRA_WORKTREE_ISOLATED", raising=False)
    monkeypatch.delenv("CODEVIRA_INIT_PER_PROJECT", raising=False)
    monkeypatch.setattr(paths, "get_global_home", lambda: cv)
    monkeypatch.setattr(paths, "_get_git_remote_url", lambda p: None)
    paths.invalidate_data_dir_cache()
    monkeypatch.setattr(ide, "_resolve_command", lambda: (CMD, sys.executable))
    monkeypatch.setattr(ide, "detect_installed_ides", lambda root: ["claude"])
    calls: list[int] = []
    monkeypatch.setattr(
        daemon_client, "ensure_running", lambda *a, **k: calls.append(1) or True
    )
    # Never let a test aim a real `claude` CLI at the machine.
    monkeypatch.setattr(ide, "_claude_cli_path", lambda: None)
    proj = _repo(tmp_path / "work" / "proj")
    other = _repo(tmp_path / "work" / "other")
    return type(
        "Env",
        (),
        {
            "home": home,
            "cv": cv,
            "proj": proj,
            "other": other,
            "tmp": tmp_path,
            "ensure_calls": calls,
            "claude": home / ".claude.json",
        },
    )


def _plist(e) -> Path:
    """Install a (fake) launchd agent where the code looks for it: the suite's
    own LaunchAgents folder (conftest), never the real one."""
    from mcp_server.daemon_service import default_plist_path

    p = default_plist_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("<plist/>")
    return p


def _entries(e, root: Path) -> dict:
    data = json.loads(e.claude.read_text(encoding="utf-8"))
    key = ide.claude_project_key(root)
    return (data.get("projects", {}).get(key, {})).get("mcpServers", {})


def _run_cli(monkeypatch, capsys, cwd: Path, *argv: str) -> tuple[int, str, str]:
    from mcp_server import cli

    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "argv", ["codevira", *argv])
    paths.invalidate_data_dir_cache()
    try:
        cli.main()
        rc = 0
    except SystemExit as exc:
        rc = int(exc.code or 0)
    out = capsys.readouterr()
    return rc, out.out, out.err


def _is_stdio(entry: dict) -> bool:
    return "command" in entry and "url" not in entry


def _switch(e, root: Path) -> None:
    """Put ``root`` on the daemon the way `setup --daemon` does."""
    e.claude.write_text(
        json.dumps(
            {
                "projects": {
                    str(root): {
                        "mcpServers": {
                            "codevira-x": {
                                "type": "stdio",
                                "command": CMD,
                                "args": ["--project-dir", str(root)],
                            }
                        }
                    }
                }
            }
        )
    )
    results, _ = sd.enable_daemon([root])
    assert any(r.status == "written" for r in results)


# ── mode detection ─────────────────────────────────────────────────────────


class TestModeDetection:
    def test_nothing_set_up_is_inactive(self, env):
        assert sd.daemon_mode_active() is False

    def test_a_merely_running_daemon_is_not_opt_in(self, env):
        # the fixture already wrote daemon.json + a token
        assert (env.cv / "daemon" / "daemon.json").is_file()
        assert sd.daemon_mode_active() is False

    def test_installed_launchd_agent_is_opt_in(self, env):
        _plist(env)
        assert sd.daemon_mode_active() is True

    def test_a_recorded_switch_is_opt_in(self, env):
        _switch(env, env.proj)
        assert sd.daemon_mode_active() is True

    def test_a_fully_reverted_switch_is_not(self, env):
        _switch(env, env.proj)
        sd.disable_daemon([env.proj])
        assert sd.daemon_mode_active() is False


class TestPerProjectOptOut:
    def test_a_project_switched_back_stays_on_stdio_on_init_rerun(
        self, env, monkeypatch, capsys
    ):
        """`setup --no-daemon` in one project is an explicit opt-out: re-running
        `init` there must not put it back on the daemon, even with the launchd
        agent installed for the user's other projects."""
        _plist(env)
        _switch(env, env.proj)
        sd.disable_daemon([env.proj])
        assert sd.daemon_mode_active() is True  # the user is still opted in
        assert sd.daemon_mode_active(env.proj) is False  # but not this project
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "init")
        assert rc == 0, err
        servers = _entries(env, env.proj)
        assert servers and all(_is_stdio(v) for v in servers.values()), servers
        assert "MCP mode: per-tool stdio" in out

    def test_switching_it_on_again_is_honoured(self, env):
        _plist(env)
        _switch(env, env.proj)
        sd.disable_daemon([env.proj])
        _switch(env, env.proj)
        assert sd.daemon_mode_active(env.proj) is True


# ── init / setup in daemon mode ────────────────────────────────────────────


class TestInitInDaemonMode:
    def test_new_project_gets_a_daemon_entry_only(self, env, monkeypatch, capsys):
        _plist(env)
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "init")
        assert rc == 0, err
        servers = _entries(env, env.proj)
        assert len(servers) == 1, servers
        entry = next(iter(servers.values()))
        assert entry["type"] == "http" and entry["url"] == URL
        assert entry["headers"]["X-Codevira-Project"] == str(env.proj)
        assert not any(_is_stdio(v) for v in servers.values())
        mcp_json = env.proj / ".mcp.json"
        assert not mcp_json.exists() or "codevira" not in mcp_json.read_text()
        assert "MCP mode: shared daemon" in out
        assert env.ensure_calls, "the daemon must be started when needed"
        # the token lives only in the user-level file, which is 0600
        if sys.platform != "win32":  # no POSIX mode bits; the profile ACL
            assert (env.claude.stat().st_mode & 0o777) == 0o600
        for p in env.proj.rglob("*"):
            if p.is_file() and ".git" not in p.parts:
                assert TOKEN not in p.read_text(errors="ignore"), p

    def test_init_rerun_keeps_a_switched_entry_byte_identical(
        self, env, monkeypatch, capsys
    ):
        _switch(env, env.proj)  # mode active through the manifest alone
        before = _entries(env, env.proj)
        assert len(before) == 1 and next(iter(before.values()))["type"] == "http"
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "init")
        assert rc == 0, err
        assert json.dumps(_entries(env, env.proj), sort_keys=True) == json.dumps(
            before, sort_keys=True
        )
        assert "MCP mode: shared daemon" in out

    def test_plain_setup_rerun_keeps_a_switched_entry(self, env, monkeypatch, capsys):
        _switch(env, env.proj)
        before = _entries(env, env.proj)
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "setup", "--yes")
        assert rc == 0, err
        assert json.dumps(_entries(env, env.proj), sort_keys=True) == json.dumps(
            before, sort_keys=True
        )
        assert "MCP mode: shared daemon" in out

    def test_setup_in_a_new_project_writes_the_daemon_entry(
        self, env, monkeypatch, capsys
    ):
        _plist(env)
        rc, out, err = _run_cli(monkeypatch, capsys, env.other, "setup", "--yes")
        assert rc == 0, err
        entry = next(iter(_entries(env, env.other).values()))
        assert entry["url"] == URL
        assert entry["headers"]["X-Codevira-Project"] == str(env.other)

    def test_no_daemon_forces_stdio(self, env, monkeypatch, capsys):
        _plist(env)
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "init", "--no-daemon")
        assert rc == 0, err
        servers = _entries(env, env.proj)
        assert servers and all(_is_stdio(v) for v in servers.values()), servers
        assert "MCP mode: per-tool stdio" in out

    def test_no_daemon_overrides_an_existing_daemon_entry(
        self, env, monkeypatch, capsys
    ):
        _switch(env, env.proj)
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "init", "--no-daemon")
        assert rc == 0, err
        assert all(_is_stdio(v) for v in _entries(env, env.proj).values())


class TestInactiveModeIsUnchanged:
    def test_init_writes_stdio(self, env, monkeypatch, capsys):
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "init")
        assert rc == 0, err
        servers = _entries(env, env.proj)
        assert servers and all(_is_stdio(v) for v in servers.values()), servers
        assert "MCP mode: per-tool stdio" in out
        assert not env.ensure_calls  # the daemon is not touched

    def test_setup_writes_stdio(self, env, monkeypatch, capsys):
        rc, out, err = _run_cli(monkeypatch, capsys, env.proj, "setup", "--yes")
        assert rc == 0, err
        servers = _entries(env, env.proj)
        assert servers and all(_is_stdio(v) for v in servers.values()), servers
        assert not env.ensure_calls


# ── never downgrade ────────────────────────────────────────────────────────


class TestNeverDowngrade:
    """Mode is INACTIVE here (no plist, no manifest): the entry was switched by
    hand or the manifest was lost. Nothing may turn it back into stdio."""

    def _seed(self, e, root: Path) -> bytes:
        entry = {
            "type": "http",
            "url": URL,
            "headers": {
                "Authorization": f"Bearer {TOKEN}",
                "X-Codevira-Project": str(root),
            },
        }
        e.claude.write_text(
            json.dumps({"projects": {str(root): {"mcpServers": {"codevira-p": entry}}}})
        )
        return e.claude.read_bytes()

    def test_scoped_writer_keeps_it(self, env):
        raw = self._seed(env, env.proj)
        assert sd.daemon_mode_active() is False
        ide.inject_scoped_claude_code(env.proj, CMD, sys.executable)
        assert env.claude.read_bytes() == raw

    def test_init_and_setup_keep_it(self, env, monkeypatch, capsys):
        raw = self._seed(env, env.proj)
        assert _run_cli(monkeypatch, capsys, env.proj, "init")[0] == 0
        assert _run_cli(monkeypatch, capsys, env.proj, "setup", "--yes")[0] == 0
        assert env.claude.read_bytes() == raw

    def test_flat_file_writers_keep_it(self, env):
        cursor = ide._cursor_global_config_path()
        cursor.parent.mkdir(parents=True)
        daemon_entry = {
            "url": URL,
            "headers": {"X-Codevira-Project": "${workspaceFolder}"},
        }
        cursor.write_text(json.dumps({"mcpServers": {"codevira": daemon_entry}}))
        raw = cursor.read_bytes()
        ide.inject_global_cursor(CMD, sys.executable)
        assert json.loads(cursor.read_bytes()) == json.loads(raw)
        proj_cursor = ide._cursor_config_path(env.proj)
        proj_cursor.parent.mkdir(parents=True)
        proj_cursor.write_text(json.dumps({"mcpServers": {"codevira": daemon_entry}}))
        raw2 = proj_cursor.read_bytes()
        ide._inject_cursor(env.proj, CMD, sys.executable)
        assert json.loads(proj_cursor.read_bytes()) == json.loads(raw2)
        # the stale-entry cleanup must not remove it either
        assert ide.heal_stale_registration(env.proj) == []
        assert json.loads(proj_cursor.read_bytes()) == json.loads(raw2)

    def test_register_all_keeps_it(self, env, monkeypatch):
        from mcp_server import register_all as ra

        self._seed(env, env.proj)
        monkeypatch.setattr(
            ra,
            "discover_projects",
            lambda extra=None: ra.Discovery(
                projects=[str(env.proj), str(env.other)],
                nested_excluded=[],
                scan_roots=[],
            ),
        )
        ra.register_all()
        data = json.loads(env.claude.read_text())
        # untouched, under the key it was seeded with
        mine = data["projects"][str(env.proj)]["mcpServers"]
        assert list(mine) == ["codevira-p"] and mine["codevira-p"]["url"] == URL
        # the project that was NOT on the daemon is registered as before
        other = data["projects"][ide.claude_project_key(env.other)]["mcpServers"]
        assert other and all(_is_stdio(v) for v in other.values())

    def test_explicit_opt_out_is_the_only_way_down(self, env):
        self._seed(env, env.proj)
        with ide.allow_stdio_downgrade():
            ide.inject_scoped_claude_code(env.proj, CMD, sys.executable)
        assert all(_is_stdio(v) for v in _entries(env, env.proj).values())


# ── worktrees ──────────────────────────────────────────────────────────────


class TestWorktree:
    def _wt(self, env) -> Path:
        wt = env.tmp / "work" / "proj-wt"
        _git(env.proj, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
        return wt.resolve()

    def test_init_is_refused_with_the_pointer(self, env, monkeypatch, capsys):
        _plist(env)
        wt = self._wt(env)
        rc, out, err = _run_cli(monkeypatch, capsys, wt, "init")
        assert rc == 1
        assert str(env.proj) in err
        assert "Worktrees use the main project's MCP entry automatically" in err
        assert not env.claude.exists()

    def test_setup_in_a_worktree_writes_no_entry(self, env, monkeypatch, capsys):
        _plist(env)
        wt = self._wt(env)
        rc, out, err = _run_cli(monkeypatch, capsys, wt, "setup", "--yes")
        assert rc == 0, err
        assert str(wt) not in (env.claude.read_text() if env.claude.exists() else "")
        assert "uses that project's entry" in out


# ── --all-projects ─────────────────────────────────────────────────────────


class TestAllProjects:
    def _register(self, e, *roots: Path) -> None:
        projects = {}
        for r in roots:
            projects[str(r)] = {
                "mcpServers": {
                    "codevira-x": {
                        "type": "stdio",
                        "command": CMD,
                        "args": ["--project-dir", str(r)],
                    }
                }
            }
        e.claude.write_text(json.dumps({"projects": projects}))

    def test_summary_line_and_idempotency(self, env, capsys):
        self._register(env, env.proj, env.other)
        rc = sd.cmd_setup_daemon(enable=True, all_projects=True)
        first = capsys.readouterr().out.strip().splitlines()
        assert rc == 0
        assert first[-1] == "2 projects now use the shared daemon, 0 unchanged"
        for root in (env.proj, env.other):
            (entry,) = _entries(env, root).values()
            assert entry["url"] == URL
        raw = env.claude.read_bytes()
        backups = sorted((env.cv / "backups" / "client-configs").iterdir())

        rc = sd.cmd_setup_daemon(enable=True, all_projects=True)
        second = capsys.readouterr().out.strip().splitlines()
        assert rc == 0
        assert second[-1] == "2 projects now use the shared daemon, 2 unchanged"
        assert env.claude.read_bytes() == raw
        assert sorted((env.cv / "backups" / "client-configs").iterdir()) == backups

    def test_partial_run_counts_only_the_changed(self, env, capsys):
        self._register(env, env.proj, env.other)
        sd.enable_daemon([env.proj])
        sd.cmd_setup_daemon(enable=True, all_projects=True)
        last = capsys.readouterr().out.strip().splitlines()[-1]
        assert last == "2 projects now use the shared daemon, 1 unchanged"
