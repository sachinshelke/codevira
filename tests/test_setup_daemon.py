"""`codevira setup --daemon / --no-daemon` and `codevira connect`.

What this file defends
----------------------
* Each client ends up with exactly the documented entry shape, and nothing
  else in its config changes.
* Idempotent: a second `--daemon` writes nothing and makes no new backup.
* Round trip: original -> --daemon -> --no-daemon gives the original BYTES
  back; if the user edited the file in between, only our entries are reverted.
* Every file is backed up BEFORE it is written; --dry-run writes nothing at all
  (not even the token); an invalid config is left untouched while the rest
  proceeds; an absent client is skipped.
* The bearer token never lands in a project-level file.
* `codevira connect` really bridges stdio to a real daemon subprocess (initialize,
  tools/list, a record_decision that lands in the RIGHT project) and turns a
  down/refusing daemon into an error reply, not a hang.
* The suite-wide guard that notices a test writing into the real editor configs.

Every test runs under a temp HOME and temp CODEVIRA_HOME.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcp_server import daemon_client
from mcp_server import ide_inject as ide
from mcp_server import setup_daemon as sd

REPO = Path(__file__).resolve().parent.parent
TOKEN = "tok-SECRET-0123456789abcdef"
CMD = "/opt/codevira/bin/codevira"


# ── environment ────────────────────────────────────────────────────────────


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cvhome = tmp_path / "cvhome"
    (cvhome / "daemon").mkdir(parents=True)
    (cvhome / "daemon" / "token").write_text(TOKEN + "\n")
    (cvhome / "daemon" / "daemon.json").write_text(json.dumps({"port": 7117}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CODEVIRA_HOME", str(cvhome))
    monkeypatch.delenv("CODEX_HOME", raising=False)  # never aim at a real ~/.codex
    from mcp_server import paths

    monkeypatch.setattr(paths, "get_global_home", lambda: cvhome)
    assert Path.home() == home  # path helpers must follow HOME at call time
    monkeypatch.setattr(ide, "_resolve_command", lambda: (CMD, sys.executable))
    monkeypatch.setattr(daemon_client, "ensure_running", lambda *a, **k: True)
    proj = tmp_path / "work" / "proj"
    other = tmp_path / "work" / "other"
    for p in (proj, other):
        (p / ".codevira").mkdir(parents=True)
    return type(
        "Env",
        (),
        {
            "home": home,
            "cv": cvhome,
            "proj": proj.resolve(),
            "other": other.resolve(),
            "tmp": tmp_path,
        },
    )


def _detect(monkeypatch, *clients):
    monkeypatch.setattr(ide, "detect_installed_ides", lambda root: list(clients))


def _stdio(root, ide_name):
    return {
        "type": "stdio",
        "command": CMD,
        "args": ["--project-dir", str(root)],
        "env": {"CODEVIRA_IDE": ide_name},
    }


def _w(path: Path, obj) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return text.encode()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fixtures(e):
    """Write every client's 'before' config. Returns {name: path}."""
    p = {}
    p["claude"] = e.home / ".claude.json"
    _w(
        p["claude"],
        {
            "numStartups": 7,
            "oauthAccount": {"emailAddress": "dev@example.com", "name": "Zoë"},
            "mcpServers": {"global-other": {"command": "x", "args": []}},
            "projects": {
                str(e.proj): {
                    "allowedTools": ["Bash"],
                    "mcpServers": {
                        "codevira-proj": _stdio(e.proj, "claude_code"),
                        "keepme": {"command": "keep", "args": ["1"]},
                    },
                },
                str(e.other): {
                    "mcpServers": {"codevira-other": _stdio(e.other, "claude_code")}
                },
            },
        },
    )
    p["mcp_json"] = e.proj / ".mcp.json"
    _w(
        p["mcp_json"],
        {
            "mcpServers": {
                "codevira": _stdio(e.proj, "claude_code"),
                "teammate": {"command": "t"},
            }
        },
    )
    p["cursor"] = e.home / ".cursor" / "mcp.json"
    _w(
        p["cursor"],
        {
            "mcpServers": {
                "codevira": {
                    "command": CMD,
                    "args": [],
                    "env": {"CODEVIRA_IDE": "cursor"},
                },
                "figma": {"url": "https://example.com/mcp"},
            }
        },
    )
    p["cursor_proj"] = e.proj / ".cursor" / "mcp.json"
    _w(
        p["cursor_proj"],
        {"mcpServers": {"codevira": _stdio(e.proj, "cursor"), "z": {"command": "z"}}},
    )
    p["anti"] = e.home / ".gemini" / "antigravity" / "mcp_config.json"
    _w(
        p["anti"],
        {
            "mcpServers": {
                "codevira-proj": {
                    "$typeName": "exa.cascade_plugins_pb.CascadePluginCommandTemplate",
                    "command": CMD,
                    "args": ["--project-dir", str(e.proj)],
                },
                "other-tool": {"command": "o"},
            }
        },
    )
    p["desktop"] = ide._claude_desktop_config_path()
    _w(
        p["desktop"],
        {
            "globalShortcut": "Cmd+Space",
            "mcpServers": {
                "codevira-proj": {
                    "command": CMD,
                    "args": ["--project-dir", str(e.proj)],
                    "env": {"CODEVIRA_IDE": "claude_desktop"},
                },
                "fs": {"command": "npx", "args": ["fs"]},
            },
        },
    )
    return p


ALL = ("claude", "cursor", "antigravity", "claude_desktop")
URL = "http://127.0.0.1:7117/mcp"


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _run(enable, projects, **kw):
    fn = sd.enable_daemon if enable else sd.disable_daemon
    return fn([Path(p) for p in projects], **kw)


def _status(results):
    return {(r.client, str(r.path)): r.status for r in results}


# ── entry shapes ───────────────────────────────────────────────────────────


def test_every_client_gets_its_documented_shape(env, monkeypatch):
    _detect(monkeypatch, *ALL)
    p = _fixtures(env)
    before = {k: _load(v) for k, v in p.items()}
    results, _ = _run(True, [env.proj])
    assert not [r for r in results if r.status in ("refused", "failed")]
    root = str(env.proj)

    def hdr(ide: str) -> dict:
        # X-Codevira-IDE (4.3.1): names the tool in each record's provenance;
        # an HTTP entry cannot pass CODEVIRA_IDE as an env var.
        return {
            "Authorization": f"Bearer {TOKEN}",
            "X-Codevira-Project": root,
            "X-Codevira-IDE": ide,
        }

    c = _load(p["claude"])
    # codevira goes under the key Claude Code reads; the user's own servers
    # and settings stay where they were
    scoped = c["projects"][ide.claude_project_key(root)]["mcpServers"]
    assert scoped["codevira-proj"] == {
        "type": "http",
        "url": URL,
        "headers": hdr("claude_code"),
    }
    assert (
        c["projects"][root]["mcpServers"]["keepme"]
        == before["claude"]["projects"][root]["mcpServers"]["keepme"]
    )
    # untouched: everything else, incl. the other project and unicode
    assert c["projects"][str(env.other)] == before["claude"]["projects"][str(env.other)]
    assert c["oauthAccount"] == before["claude"]["oauthAccount"]
    assert c["mcpServers"] == before["claude"]["mcpServers"]
    assert c["projects"][root]["allowedTools"] == ["Bash"]

    # project-level stdio entry removed from .mcp.json, teammate entry kept
    assert _load(p["mcp_json"]) == {"mcpServers": {"teammate": {"command": "t"}}}

    cur = _load(p["cursor"])["mcpServers"]
    assert cur["codevira"] == {
        "url": URL,
        "headers": {
            "Authorization": f"Bearer {TOKEN}",
            "X-Codevira-Project": "${workspaceFolder}",
            "X-Codevira-IDE": "cursor",
        },
    }
    assert cur["figma"] == {"url": "https://example.com/mcp"}
    assert _load(p["cursor_proj"]) == {"mcpServers": {"z": {"command": "z"}}}

    an = _load(p["anti"])["mcpServers"]
    assert an["codevira-proj"] == {"serverUrl": URL, "headers": hdr("antigravity")}
    assert an["other-tool"] == {"command": "o"}

    dk = _load(p["desktop"])
    assert dk["globalShortcut"] == "Cmd+Space"
    assert dk["mcpServers"]["codevira-proj"] == {
        "command": CMD,
        "args": ["connect", "--project", root],
        "env": {"CODEVIRA_IDE": "claude_desktop"},
    }
    assert dk["mcpServers"]["fs"] == {"command": "npx", "args": ["fs"]}
    # the connector entry holds no secret at all
    assert TOKEN not in p["desktop"].read_text()


def test_new_entry_is_added_when_none_existed(env, monkeypatch):
    _detect(monkeypatch, "claude", "cursor")
    claude = env.home / ".claude.json"
    _w(claude, {"numStartups": 1})
    _run(True, [env.proj])
    root = str(env.proj)
    key = ide.claude_project_key(root)
    entry = _load(claude)["projects"][key]["mcpServers"]["codevira-proj"]
    assert entry["type"] == "http" and entry["headers"]["X-Codevira-Project"] == root


def test_antigravity_key_matches_the_stdio_writer(env, monkeypatch):
    p = env.tmp / "My Proj_2.0"
    p.mkdir()
    (env.home / ".gemini" / "antigravity").mkdir(parents=True)
    monkeypatch.setattr(
        ide, "install_antigravity_enforcement_hook", lambda *a, **k: None
    )
    ide._inject_antigravity(p, CMD, sys.executable, p.name)
    written = list(_load(ide._antigravity_config_path())["mcpServers"])
    assert written == [sd._antigravity_key(str(p))]


# ── Codex (TOML, edited as text) ───────────────────────────────────────────


def _q(path) -> str:
    """``path`` as it is written inside a TOML basic string (Windows paths
    have backslashes, which must be escaped there)."""
    return json.dumps(str(path), ensure_ascii=False)[1:-1]


def _codex_before(e) -> str:
    return f'''# Codex CLI config -- hand edited, keep my comments
model = "gpt-5-codex"
approval_policy = "on-request"   # trailing comment stays

[profiles.fast]
model = "gpt-5-mini"

# --- MCP servers ---
[mcp_servers.figma]
url = "https://mcp.figma.com/mcp"
bearer_token_env_var = "FIGMA_OAUTH_TOKEN"
http_headers = {{ "X-Figma-Region" = "us-east-1" }}

# codevira for proj (stdio, set up by `codevira setup`)
[mcp_servers.codevira-proj]
command = "{CMD}"
args = ["--project-dir", "{_q(e.proj)}"]
tool_timeout_sec = 90

[mcp_servers.codevira-proj.env]
CODEVIRA_IDE = "codex"

[mcp_servers.codevira-other]
command = "{CMD}"
args = ["--project-dir", "{_q(e.other)}"]

[mcp_servers.docs]
command = "npx"
args = [
  "-y",
  "docs-mcp",
]
instructions = """
a [mcp_servers.fake] line inside a string
"""

[projects."{_q(e.proj)}"]
trust_level = "trusted"
'''


def _codex_setup(e, monkeypatch, text=None):
    _detect(monkeypatch, "codex")
    cfg = e.home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text if text is not None else _codex_before(e), encoding="utf-8")
    return cfg


def _toml(path):
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _codex_daemon_block(e, name="codevira-proj"):
    return (
        f"[mcp_servers.{name}]\n"
        f'url = "{URL}"\n'
        f'http_headers = {{ "Authorization" = "Bearer {TOKEN}", '
        f'"X-Codevira-Project" = "{_q(e.proj)}", "X-Codevira-IDE" = "codex" }}\n'
    )


def test_codex_entry_replaces_only_its_own_table(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    before = cfg.read_text()
    results, _ = _run(True, [env.proj])
    assert [r.status for r in results] == ["written"]
    after = cfg.read_text()
    old_block = (
        "[mcp_servers.codevira-proj]\n"
        f'command = "{CMD}"\n'
        f'args = ["--project-dir", "{_q(env.proj)}"]\n'
        "tool_timeout_sec = 90\n\n"
        "[mcp_servers.codevira-proj.env]\n"
        'CODEVIRA_IDE = "codex"\n'
    )
    assert old_block in before
    # every other byte is unchanged: swapping the block back gives the original
    assert after.replace(_codex_daemon_block(env), old_block) == before
    t = _toml(cfg)["mcp_servers"]
    assert t["codevira-proj"] == {
        "url": URL,
        "http_headers": {
            "Authorization": f"Bearer {TOKEN}",
            "X-Codevira-Project": str(env.proj),
            "X-Codevira-IDE": "codex",
        },
    }
    assert t["codevira-other"]["args"] == ["--project-dir", str(env.other)]
    assert t["figma"]["http_headers"] == {"X-Figma-Region": "us-east-1"}
    assert "fake" not in t and "a [mcp_servers.fake]" in t["docs"]["instructions"]


def test_codex_new_entry_is_appended_and_named_by_slug(env, monkeypatch):
    start = 'model = "x"\n[mcp_servers.a]\ncommand = "a"\n'
    cfg = _codex_setup(env, monkeypatch, start)
    _run(True, [env.proj])
    assert cfg.read_text() == start + "\n" + _codex_daemon_block(env)


def test_codex_file_is_created_when_codex_is_installed_but_has_no_config(
    env, monkeypatch
):
    _detect(monkeypatch, "codex")
    (env.home / ".codex").mkdir()
    results, _ = _run(True, [env.proj])
    cfg = env.home / ".codex" / "config.toml"
    assert results[0].status == "written" and results[0].backup is None
    assert cfg.read_text() == _codex_daemon_block(env)
    _run(False, [env.proj])
    assert not cfg.exists()  # we created it, so we remove it


def test_codex_not_installed_creates_nothing(env, monkeypatch):
    _detect(monkeypatch, "codex")  # e.g. only an AGENTS.md was found
    monkeypatch.setattr("shutil.which", lambda *_: None)
    results, notes = _run(True, [env.proj])
    assert results == [] and any("Codex" in n for n in notes)
    assert not (env.home / ".codex").exists()


def test_codex_round_trip_restores_original_bytes(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    original = cfg.read_bytes()
    _run(True, [env.proj])
    assert cfg.read_bytes() != original
    results, _ = _run(False, [env.proj])
    assert results[0].status == "written"
    assert cfg.read_bytes() == original


def test_codex_round_trip_with_crlf_and_no_trailing_newline(env, monkeypatch):
    text = _codex_before(env).replace("\n", "\r\n").rstrip("\r\n")
    cfg = _codex_setup(env, monkeypatch, "")
    cfg.write_bytes(text.encode())
    _run(True, [env.proj])
    raw = cfg.read_bytes()
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    _toml(cfg)
    _run(False, [env.proj])
    assert cfg.read_bytes() == text.encode()


def test_codex_idempotent(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    _run(True, [env.proj])
    snap = cfg.read_bytes()
    nb = len(list((env.cv / "backups" / "client-configs").iterdir()))
    results, _ = _run(True, [env.proj])
    assert [r.status for r in results] == ["unchanged"]
    assert cfg.read_bytes() == snap
    assert len(list((env.cv / "backups" / "client-configs").iterdir())) == nb


def test_codex_backup_holds_original_and_is_made_before_write(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    original = cfg.read_bytes()
    seen = {}
    real = sd._write_atomic

    def spy(path, text, mode):
        backups = list((env.cv / "backups" / "client-configs").iterdir())
        seen["at_write"] = [b.read_bytes() for b in backups]
        real(path, text, mode)

    monkeypatch.setattr(sd, "_write_atomic", spy)
    results, _ = _run(True, [env.proj])
    assert seen["at_write"] == [original]
    b = Path(results[0].backup)
    assert b.parent == env.cv / "backups" / "client-configs"
    assert b.read_bytes() == original


def test_codex_revert_after_user_edit_only_touches_our_table(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    _run(True, [env.proj])
    edited = cfg.read_text().replace("gpt-5-codex", "gpt-6") + "\n[extra]\nk = 1\n"
    cfg.write_text(edited)
    results, _ = _run(False, [env.proj])
    assert results[0].status == "written" and results[0].detail == "reverted entries"
    t = _toml(cfg)
    assert t["model"] == "gpt-6" and t["extra"] == {"k": 1}
    assert t["mcp_servers"]["codevira-proj"] == {
        "command": CMD,
        "args": ["--project-dir", str(env.proj)],
        "tool_timeout_sec": 90,
        "env": {"CODEVIRA_IDE": "codex"},
    }
    assert "# --- MCP servers ---" in cfg.read_text()


def test_codex_revert_without_a_manifest_writes_a_stdio_entry(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    _run(True, [env.proj])
    (env.cv / "daemon" / "client-configs.json").unlink()
    _run(False, [env.proj])
    e = _toml(cfg)["mcp_servers"]["codevira-proj"]
    assert e["command"] == CMD and e["args"] == ["--project-dir", str(env.proj)]
    assert e["env"] == {"CODEVIRA_IDE": "codex"} and "url" not in e


def test_codex_one_table_per_project_and_each_reverts_alone(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    original = cfg.read_bytes()
    _run(True, [env.proj, env.other])
    t = _toml(cfg)["mcp_servers"]
    assert t["codevira-other"]["http_headers"]["X-Codevira-Project"] == str(env.other)
    assert t["codevira-proj"]["http_headers"]["X-Codevira-Project"] == str(env.proj)
    _run(False, [env.proj])
    t = _toml(cfg)["mcp_servers"]
    assert "url" not in t["codevira-proj"] and "url" in t["codevira-other"]
    _run(False, [env.other])
    assert cfg.read_bytes() == original


def test_codex_dry_run_writes_nothing_and_redacts(env, monkeypatch, capsys):
    cfg = _codex_setup(env, monkeypatch)
    (env.cv / "daemon" / "token").unlink()
    snap = cfg.read_bytes()
    results, _ = _run(True, [env.proj], dry_run=True)
    assert [r.status for r in results] == ["planned"]
    assert cfg.read_bytes() == snap
    assert not (env.cv / "backups").exists()
    assert not (env.cv / "daemon" / "token").exists()
    assert not (env.cv / "daemon" / "client-configs.json").exists()
    monkeypatch.chdir(env.proj)
    from mcp_server import paths

    monkeypatch.setattr(paths, "get_project_root", lambda: env.proj)
    assert sd.cmd_setup_daemon(enable=True, dry_run=True) == 0
    out = capsys.readouterr().out
    assert "mcp_servers.codevira-proj" in out and "Bearer ***" in out
    assert TOKEN not in out


@pytest.mark.parametrize(
    "text",
    [
        "model = [unterminated\n",  # not TOML at all
        'mcp_servers = { codevira-proj = { command = "x" } }\n',  # inline table
        '[mcp_servers]\ncodevira-proj = { command = "x" }\n',  # inline in table
        '[mcp_servers]\ncodevira-proj.command = "x"\n',  # dotted keys
        '[[mcp_servers.codevira-proj]]\ncommand = "x"\n',  # array of tables
        '[mcp_servers.codevira-proj]\ncommand = "x"\n[other]\nk = 1\n'
        '[mcp_servers.codevira-proj.env]\nA = "b"\n',  # interleaved
        'mcp_servers = { a = { command = "x" } }\n',  # inline parent, new entry
    ],
)
def test_codex_ambiguous_config_is_refused_untouched(env, monkeypatch, text):
    cfg = _codex_setup(env, monkeypatch, text)
    _detect(monkeypatch, "codex", "cursor")
    cursor = env.home / ".cursor" / "mcp.json"
    _w(cursor, {"mcpServers": {}})
    results, _ = _run(True, [env.proj])
    st = _status(results)
    assert st[("codex", str(cfg))] == "refused"
    assert cfg.read_text() == text
    assert st[("cursor", str(cursor))] == "written"  # the rest proceeds
    assert str(cfg) not in _manifest(env)["files"]
    assert not any(
        b.name.endswith("config.toml")
        for b in (env.cv / "backups" / "client-configs").iterdir()
    )


def test_codex_token_only_in_user_level_file_with_mode_0600(env, monkeypatch):
    cfg = _codex_setup(env, monkeypatch)
    cfg.chmod(0o644)
    project_codex = env.proj / ".codex" / "config.toml"
    project_codex.parent.mkdir()
    project_codex.write_text('model = "p"\n')
    _run(True, [env.proj])
    assert TOKEN in cfg.read_text()
    if sys.platform != "win32":  # no POSIX mode bits; the profile ACL covers it
        assert (cfg.stat().st_mode & 0o777) == 0o600
    assert project_codex.read_text() == 'model = "p"\n'
    leaked = [
        str(f)
        for f in env.proj.rglob("*")
        if f.is_file() and TOKEN in f.read_text(errors="replace")
    ]
    assert leaked == []


def test_codex_honours_codex_home(env, monkeypatch):
    _detect(monkeypatch, "codex")
    alt = env.tmp / "alt-codex"
    alt.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(alt))
    _run(True, [env.proj])
    assert (alt / "config.toml").read_text() == _codex_daemon_block(env)
    assert not (env.home / ".codex").exists()


def test_codex_reuses_an_existing_entry_name_for_the_project(env, monkeypatch):
    text = (
        "[mcp_servers.codevira-memory]\n"
        f'command = "{CMD}"\n'
        f'args = ["--project-dir", "{_q(env.proj)}"]\n'
    )
    cfg = _codex_setup(env, monkeypatch, text)
    _run(True, [env.proj])
    t = _toml(cfg)["mcp_servers"]
    assert list(t) == ["codevira-memory"] and t["codevira-memory"]["url"] == URL


def test_real_home_guard_fingerprints_codex_entries(tmp_path):
    sys.path.insert(0, str(Path(__file__).parent))
    from _real_home_guard import fingerprint

    home = tmp_path / "h"
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('model = "a"\n[mcp_servers.x]\ncommand = "x"\n')
    base = fingerprint(home)
    cfg.write_text('model = "b"\n[mcp_servers.x]\ncommand = "y"\n')
    assert fingerprint(home) == base  # unrelated churn: no alarm
    cfg.write_text(cfg.read_text() + '[mcp_servers.codevira-p]\nurl = "u"\n')
    assert fingerprint(home) != base  # a leaked codevira entry: alarm


# ── idempotency / backups / round trip ─────────────────────────────────────


def test_idempotent(env, monkeypatch):
    _detect(monkeypatch, *ALL)
    p = _fixtures(env)
    _run(True, [env.proj])
    snap = {k: _sha(v) for k, v in p.items()}
    nbackups = len(list((env.cv / "backups" / "client-configs").iterdir()))
    results, _ = _run(True, [env.proj])
    assert {r.status for r in results} == {"unchanged"}
    assert {k: _sha(v) for k, v in p.items()} == snap
    assert len(list((env.cv / "backups" / "client-configs").iterdir())) == nbackups


def test_backup_exists_and_holds_the_original_bytes(env, monkeypatch):
    _detect(monkeypatch, *ALL)
    p = _fixtures(env)
    original = {k: v.read_bytes() for k, v in p.items()}
    results, _ = _run(True, [env.proj])
    written = [r for r in results if r.status == "written"]
    assert len(written) == len(p)
    for r in written:
        assert r.backup, r.path
        b = Path(r.backup)
        assert b.parent == env.cv / "backups" / "client-configs"
        assert b.read_bytes() == next(v for k, v in original.items() if p[k] == r.path)


def test_round_trip_restores_original_bytes(env, monkeypatch):
    _detect(monkeypatch, *ALL)
    p = _fixtures(env)
    original = {k: v.read_bytes() for k, v in p.items()}
    _run(True, [env.proj])
    assert any(v.read_bytes() != original[k] for k, v in p.items())
    results, _ = _run(False, [env.proj])
    assert not [r for r in results if r.status in ("refused", "failed")]
    for k, v in p.items():
        assert v.read_bytes() == original[k], k


def test_revert_after_user_edit_only_touches_our_entries(env, monkeypatch):
    _detect(monkeypatch, "claude", "antigravity")
    p = _fixtures(env)
    _run(True, [env.proj])
    root = str(env.proj)
    c = _load(p["claude"])
    c["numStartups"] = 99  # the client rewrote its own state meanwhile
    c["projects"][root]["mcpServers"]["new-user-server"] = {"command": "n"}
    _w(p["claude"], c)
    _run(False, [env.proj])
    after = _load(p["claude"])
    assert after["numStartups"] == 99
    assert after["projects"][root]["mcpServers"]["new-user-server"] == {"command": "n"}
    assert after["projects"][root]["mcpServers"]["codevira-proj"] == _stdio(
        env.proj, "claude_code"
    )
    assert _load(p["mcp_json"])["mcpServers"]["codevira"] == _stdio(
        env.proj, "claude_code"
    )
    anti = _load(p["anti"])["mcpServers"]["codevira-proj"]
    assert anti["args"] == ["--project-dir", root] and "headers" not in anti


def test_revert_without_a_manifest_rewrites_stdio_entries(env, monkeypatch):
    _detect(monkeypatch, "claude", "claude_desktop", "antigravity")
    p = _fixtures(env)
    _run(True, [env.proj])
    (env.cv / "daemon" / "client-configs.json").unlink()
    _run(False, [env.proj])
    root = str(env.proj)
    key = ide.claude_project_key(root)
    e = _load(p["claude"])["projects"][key]["mcpServers"]["codevira-proj"]
    assert e["type"] == "stdio" and e["args"] == ["--project-dir", root]
    d = _load(p["desktop"])["mcpServers"]["codevira-proj"]
    assert d["args"] == ["--project-dir", root] and d["command"] == CMD
    a = _load(p["anti"])["mcpServers"]["codevira-proj"]
    assert a["args"] == ["--project-dir", root]


def test_daemon_switch_drops_bare_desktop_entry(env, monkeypatch):
    """A legacy project-less `codevira` entry in Claude Desktop would keep a
    stdio process running beside the daemon; the switch removes it and
    leaves other servers alone."""
    _detect(monkeypatch, "claude_desktop")
    p = _fixtures(env)
    d = _load(p["desktop"])
    d["mcpServers"]["codevira"] = {
        "command": CMD,
        "args": [],
        "env": {"CODEVIRA_IDE": "claude_desktop"},
    }
    _w(p["desktop"], d)
    original = p["desktop"].read_bytes()
    _run(True, [env.proj])
    m = _load(p["desktop"])["mcpServers"]
    assert "codevira" not in m
    assert m["codevira-proj"]["args"][:1] == ["connect"]
    assert m["fs"] == {"command": "npx", "args": ["fs"]}
    # --no-daemon puts the file back exactly as it was (documented contract).
    _run(False, [env.proj])
    assert p["desktop"].read_bytes() == original


def test_shared_cursor_entry_outlives_one_projects_revert(env, monkeypatch):
    _detect(monkeypatch, "cursor")
    p = _fixtures(env)
    original = p["cursor"].read_bytes()
    _run(True, [env.proj])
    _run(True, [env.other])
    _run(False, [env.proj])
    assert _load(p["cursor"])["mcpServers"]["codevira"]["url"] == URL
    _run(False, [env.other])
    assert p["cursor"].read_bytes() == original


# ── dry run, refusal, skip, token ──────────────────────────────────────────


def test_dry_run_writes_nothing(env, monkeypatch, capsys):
    _detect(monkeypatch, *ALL)
    p = _fixtures(env)
    (env.cv / "daemon" / "token").unlink()  # even the token must not be minted
    snap = {k: v.read_bytes() for k, v in p.items()}
    results, _ = _run(True, [env.proj], dry_run=True)
    assert {r.status for r in results} == {"planned"}
    assert {k: v.read_bytes() for k, v in p.items()} == snap
    assert not (env.cv / "backups").exists()
    assert not (env.cv / "daemon" / "token").exists()
    assert not (env.cv / "daemon" / "client-configs.json").exists()
    # the CLI path prints the plan, with the secret redacted
    monkeypatch.chdir(env.proj)
    from mcp_server import paths

    monkeypatch.setattr(paths, "get_project_root", lambda: env.proj)
    rc = sd.cmd_setup_daemon(enable=True, dry_run=True)
    out = capsys.readouterr().out
    assert rc == 0 and "(dry run) nothing written." in out
    assert "http://127.0.0.1:7117/mcp" in out and TOKEN not in out


def test_invalid_config_is_left_untouched_and_the_rest_proceeds(env, monkeypatch):
    _detect(monkeypatch, "claude", "cursor", "antigravity")
    p = _fixtures(env)
    p["cursor"].write_text('{"mcpServers": {"codevira": ')  # torn write
    bad = p["cursor"].read_bytes()
    results, _ = _run(True, [env.proj])
    st = _status(results)
    assert st[("cursor", str(p["cursor"]))] == "refused"
    assert p["cursor"].read_bytes() == bad
    assert st[("claude", str(p["claude"]))] == "written"
    assert st[("antigravity", str(p["anti"]))] == "written"
    # a refused file gets no backup and no manifest entry
    assert str(p["cursor"]) not in _manifest(env)["files"]


def test_non_object_json_is_refused(env, monkeypatch):
    _detect(monkeypatch, "cursor")
    p = env.home / ".cursor" / "mcp.json"
    p.parent.mkdir()
    p.write_text("[1, 2]")
    results, _ = _run(True, [env.proj])
    assert results[0].status == "refused" and p.read_text() == "[1, 2]"


def test_absent_client_is_skipped_and_creates_nothing(env, monkeypatch):
    _detect(monkeypatch)  # nothing installed
    results, notes = _run(True, [env.proj])
    assert results == [] and notes
    assert not (env.home / ".cursor").exists()
    assert not (env.home / ".claude.json").exists()
    assert not (env.cv / "backups").exists()


def _manifest(env):
    return json.loads((env.cv / "daemon" / "client-configs.json").read_text())


def test_token_is_never_written_into_a_project_level_file(env, monkeypatch):
    _detect(monkeypatch, *ALL)
    _fixtures(env)
    _run(True, [env.proj])
    leaked = [
        str(f)
        for f in env.proj.rglob("*")
        if f.is_file() and TOKEN in f.read_text(errors="replace")
    ]
    assert leaked == []
    # ...and the user-level files that do carry it are not world readable
    for f in (
        env.home / ".claude.json",
        env.home / ".cursor" / "mcp.json",
        env.home / ".gemini" / "antigravity" / "mcp_config.json",
    ):
        assert TOKEN in f.read_text()
        if sys.platform != "win32":  # no POSIX mode bits; the profile ACL
            assert (f.stat().st_mode & 0o077) == 0, f


def test_project_level_files_are_not_created(env, monkeypatch):
    _detect(monkeypatch, "claude", "cursor")
    _run(True, [env.proj])
    assert not (env.proj / ".mcp.json").exists()
    assert not (env.proj / ".cursor").exists()


def test_all_projects_uses_registrations_not_a_filesystem_scan(env, monkeypatch):
    _detect(monkeypatch, "claude")
    p = _fixtures(env)
    assert sorted(sd.registered_projects()) == sorted([str(env.proj), str(env.other)])
    monkeypatch.chdir(env.tmp)
    rc = sd.cmd_setup_daemon(enable=True, all_projects=True)
    assert rc == 0
    servers = _load(p["claude"])["projects"]
    other, proj = (ide.claude_project_key(r) for r in (env.other, env.proj))
    assert servers[other]["mcpServers"]["codevira-other"]["type"] == "http"
    assert servers[proj]["mcpServers"]["codevira-proj"]["type"] == "http"


# ── cli wiring ─────────────────────────────────────────────────────────────


def test_cli_flags_parse_and_are_mutually_exclusive():
    r = subprocess.run(
        [sys.executable, "-m", "mcp_server", "setup", "--daemon", "--no-daemon"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=REPO,
        env={**os.environ, "CODEVIRA_NO_UPDATE_CHECK": "1"},
    )
    assert r.returncode == 2 and "not allowed with" in r.stderr


# ── real-home guard ────────────────────────────────────────────────────────


def test_real_home_guard_detects_a_leak_and_ignores_churn(tmp_path):
    sys.path.insert(0, str(Path(__file__).parent))
    from _real_home_guard import fingerprint

    home = tmp_path / "h"
    cfg = home / ".claude.json"
    _w(cfg, {"numStartups": 1, "projects": {"/x": {"mcpServers": {}}}})
    base = fingerprint(home)
    _w(cfg, {"numStartups": 2, "projects": {"/x": {"mcpServers": {"other": {}}}}})
    assert fingerprint(home) == base  # unrelated churn: no alarm
    _w(cfg, {"projects": {"/x": {"mcpServers": {"codevira-x": {"type": "http"}}}}})
    assert fingerprint(home) != base  # a leaked codevira entry: alarm
    _w(cfg, {"numStartups": 1})
    (home / ".codevira" / "backups" / "client-configs").mkdir(parents=True)
    (home / ".codevira" / "backups" / "client-configs" / "x").write_text("b")
    assert fingerprint(home) != base  # a backup in the real home: alarm


# ── the connector, against a REAL daemon subprocess ────────────────────────


def _rpc(i, method, params=None):
    return {
        "jsonrpc": "2.0",
        "id": i,
        "method": method,
        **({"params": params} if params else {}),
    }


def _connect(project, cv_home, msgs, extra_env=None, timeout=60):
    env = {
        **os.environ,
        "CODEVIRA_HOME": str(cv_home),
        "CODEVIRA_NO_UPDATE_CHECK": "1",
        "PYTHONPATH": str(REPO) + os.pathsep + os.environ.get("PYTHONPATH", ""),
        **(extra_env or {}),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcp_server", "connect", "--project", str(project)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=project,
    )
    payload = "".join(json.dumps(m) + "\n" for m in msgs)
    t0 = time.monotonic()
    try:
        out, err = proc.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise AssertionError("connect hung after stdin EOF") from None
    return (
        proc.returncode,
        [json.loads(x) for x in out.splitlines() if x.strip()],
        err,
        time.monotonic() - t0,
    )


def test_connector_end_to_end_against_a_real_daemon(tmp_path):
    from test_daemon import _make_project, _start_daemon, _stop_daemon

    (tmp_path / "d").mkdir()
    d = _start_daemon(tmp_path / "d")
    try:
        proj_a = _make_project(tmp_path / "pa")
        proj_b = _make_project(tmp_path / "pb")
        marker = "bridge-" + hashlib.sha1(os.urandom(8)).hexdigest()[:10]
        msgs = [
            _rpc(
                1,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            ),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            _rpc(2, "tools/list"),
            _rpc(
                3,
                "tools/call",
                {
                    "name": "record_decision",
                    "arguments": {
                        "title": f"t {marker}",
                        "decision": f"{marker} one two three",
                        "rationale": "because bridge",
                        "tags": ["bridge"],
                    },
                },
            ),
        ]
        rc, replies, err, _ = _connect(proj_a, d.home, msgs)
        assert rc == 0, err
        by_id = {r.get("id"): r for r in replies}
        assert by_id[1]["result"]["serverInfo"]
        names = {t["name"] for t in by_id[2]["result"]["tools"]}
        assert {"record_decision", "list_decisions"} <= names
        assert "error" not in by_id[3], by_id[3]
        hits = {
            pr.name: [
                f
                for f in pr.rglob("*")
                if f.is_file() and marker in f.read_text(errors="replace")
            ]
            for pr in (proj_a, proj_b)
        }
        assert hits["pa"], "decision did not land in the project the bridge named"
        # Each connector process (one client window) logs under its own id.
        body = json.loads(by_id[3]["result"]["content"][0]["text"])
        assert body["session_id"].startswith("connect-"), body
        rc2, replies2, err2, _ = _connect(proj_a, d.home, msgs)
        body2 = json.loads(
            {r.get("id"): r for r in replies2}[3]["result"]["content"][0]["text"]
        )
        assert body2["session_id"].startswith("connect-")
        assert body2["session_id"] != body["session_id"]
        assert hits["pb"] == [], "decision leaked into another project"
    finally:
        _stop_daemon(d)


def test_connector_with_daemon_down_returns_an_error_not_a_hang(tmp_path):
    proj = tmp_path / "p"
    proj.mkdir()
    cv = tmp_path / "cv"  # no daemon.json, no token: default port, nothing there
    cv.mkdir()
    msgs = [
        _rpc(
            1,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        )
    ]
    rc, replies, err, secs = _connect(
        proj,
        cv,
        msgs,
        extra_env={"CODEVIRA_DAEMON_NO_AUTOSTART": "1"},
    )
    assert rc == 0 and secs < 30
    assert replies[0]["id"] == 1 and "error" in replies[0]
    assert "daemon" in replies[0]["error"]["message"].lower()


def test_connector_with_a_wrong_token_surfaces_the_refusal(tmp_path):
    from test_daemon import _start_daemon, _stop_daemon

    (tmp_path / "d").mkdir()
    d = _start_daemon(tmp_path / "d")
    try:
        # The daemon re-reads ITS token file on every request (rotation needs
        # no restart), so the wrong token must live in a separate home that
        # only the connector reads.
        import shutil

        client_home = tmp_path / "client-home"
        (client_home / "daemon").mkdir(parents=True)
        shutil.copy2(d.home / "daemon" / "daemon.json", client_home / "daemon")
        (client_home / "daemon" / "token").write_text("not-the-token\n")
        proj = tmp_path / "p"
        proj.mkdir()
        rc, replies, _, _ = _connect(
            proj,
            client_home,
            [_rpc(7, "tools/list")],
            extra_env={"CODEVIRA_DAEMON_NO_AUTOSTART": "1"},
        )
        assert rc == 0
        assert replies[0]["id"] == 7 and "401" in replies[0]["error"]["message"]
    finally:
        _stop_daemon(d)


def test_loopback_client_ignores_proxy_env(monkeypatch):
    """The daemon token must never be handed to a proxy from the environment."""
    import http.server
    import threading

    from mcp_server import egress

    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    proxy = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_port}")
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.server_port}")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        # Nothing listens on port 9; a proxied request would reach the fake
        # proxy instead (and succeed) — a direct one must fail.
        try:
            egress.open_loopback(
                "http://127.0.0.1:9/health",
                headers={"Authorization": "Bearer secret"},
                timeout=2,
            )
        except egress.LoopbackError:
            pass
        assert seen == []
    finally:
        proxy.shutdown()


# ── Claude Desktop gets no per-project fan-out; reconcile after upgrade ──────


def test_daemon_switch_adds_no_desktop_entry_for_a_project_it_lacked(env, monkeypatch):
    """Desktop chat has no project: only an entry it already had is converted,
    and the useless project-less one is removed (D000152)."""
    _detect(monkeypatch, "claude_desktop")
    p = _fixtures(env)
    d = _load(p["desktop"])
    d["mcpServers"] = {
        "codevira": {
            "command": CMD,
            "args": [],
            "env": {"CODEVIRA_IDE": "claude_desktop"},
        },
        "fs": {"command": "npx", "args": ["fs"]},
    }
    _w(p["desktop"], d)
    _run(True, [env.proj])
    m = _load(p["desktop"])["mcpServers"]
    assert [k for k in m if k.startswith("codevira")] == []
    assert m["fs"] == {"command": "npx", "args": ["fs"]}


def test_reconcile_after_upgrade_runs_once_per_install(env, monkeypatch):
    _detect(monkeypatch, "claude")
    p = _fixtures(env)
    _run(True, [env.proj])  # opted in on record
    monkeypatch.setattr(sd, "registered_projects", lambda: [str(env.proj)])
    sig = {"v": "4.3.0|1|1|1"}
    monkeypatch.setattr("mcp_server._code_identity.signature", lambda: sig["v"])
    # Something reverted one entry by hand: reconcile puts it back.
    key = ide.claude_project_key(env.proj)
    d = _load(p["claude"])
    d["projects"][key]["mcpServers"]["codevira-proj"] = _stdio(env.proj, "claude_code")
    _w(p["claude"], d)
    out = sd.reconcile_after_upgrade()
    assert out is not None and out["files_changed"] >= 1
    e = _load(p["claude"])["projects"][key]["mcpServers"]["codevira-proj"]
    assert e["type"] == "http"
    assert sd.reconcile_after_upgrade() is None  # same install: nothing to do
    sig["v"] = "4.3.1|2|2|2"
    assert sd.reconcile_after_upgrade() is not None  # new install: runs again


def test_reconcile_does_nothing_without_opt_in(env, monkeypatch):
    _detect(monkeypatch, "claude")
    p = _fixtures(env)
    before = p["claude"].read_bytes()
    monkeypatch.setattr(sd, "registered_projects", lambda: [str(env.proj)])
    assert sd.reconcile_after_upgrade() is None
    assert p["claude"].read_bytes() == before


def test_reconcile_can_be_disabled(env, monkeypatch):
    _detect(monkeypatch, "claude")
    _fixtures(env)
    _run(True, [env.proj])
    monkeypatch.setenv(sd.RECONCILE_ENV, "1")
    assert sd.reconcile_after_upgrade() is None


def test_4_3_0_entries_without_ide_header_are_upgraded(env, monkeypatch):
    """4.3.1 item 2: a 4.3.0 daemon entry has no X-Codevira-IDE. Rerunning the
    daemon setup (what the automatic post-upgrade reconcile does) must add it,
    for Claude Code, Cursor, Antigravity and Codex alike."""
    _detect(monkeypatch, *ALL, "codex")
    _fixtures(env)
    cfg = env.home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(_codex_before(env), encoding="utf-8")
    _run(True, [env.proj])

    def strip_ide(obj):
        if isinstance(obj, dict):
            return {k: strip_ide(v) for k, v in obj.items() if k != "X-Codevira-IDE"}
        return obj

    json_files = [
        f
        for f in env.home.rglob("*.json")
        if "X-Codevira-IDE" in f.read_text(encoding="utf-8")
    ]
    # Claude Code (~/.claude.json), Cursor and Antigravity carry the header.
    assert len(json_files) >= 3, json_files
    for f in json_files:  # downgrade to the 4.3.0 shape
        f.write_text(json.dumps(strip_ide(_load(f))), encoding="utf-8")
    codex = [cfg]
    assert '"X-Codevira-IDE" = "codex"' in cfg.read_text(encoding="utf-8")
    for f in codex:
        f.write_text(
            f.read_text(encoding="utf-8").replace(', "X-Codevira-IDE" = "codex"', ""),
            encoding="utf-8",
        )
    assert not any("X-Codevira-IDE" in f.read_text() for f in json_files + codex)

    results, _ = _run(True, [env.proj])
    assert not [r for r in results if r.status in ("refused", "failed")]
    for f in json_files:
        assert "X-Codevira-IDE" in f.read_text(encoding="utf-8"), f
    for f in codex:
        assert '"X-Codevira-IDE" = "codex"' in f.read_text(encoding="utf-8"), f
