"""setup_daemon.py — switch AI tools between stdio entries and the shared daemon.

``codevira setup --daemon``     replace codevira's stdio MCP entries with entries
                                that talk to the shared daemon (HTTP, or the
                                ``codevira connect`` stdio bridge for clients
                                that cannot speak HTTP).
``codevira setup --no-daemon``  put stdio entries back.

Per-client shape (the daemon names the project per request, so the client
config must carry it):

  Claude Code    ~/.claude.json  projects[<root>].mcpServers[<name>]
                 {"type":"http","url":..,"headers":{Authorization, X-Codevira-Project:<root>}}
                 A stdio ``codevira`` entry in <root>/.mcp.json is REMOVED (it
                 would run a second, stdio copy next to the daemon one).
  Cursor         ~/.cursor/mcp.json  mcpServers.codevira   (ONE entry, all projects)
                 {"url":..,"headers":{Authorization, X-Codevira-Project:"${workspaceFolder}"}}
                 A stdio entry in <root>/.cursor/mcp.json is REMOVED (a project
                 entry would shadow the global one).
  Antigravity    ~/.gemini/{config,antigravity}/mcp_config.json  mcpServers[<name>]
                 {"serverUrl":..,"headers":{Authorization, X-Codevira-Project:<root>}}
  Claude Desktop claude_desktop_config.json  mcpServers[<name>]  (stdio only)
                 {"command":<codevira>,"args":["connect","--project",<root>]}
  Codex          NOT wired: codevira has no Codex MCP writer today (tier-2,
                 AGENTS.md only) and its TOML cannot be round-tripped with the
                 stdlib. It keeps whatever it has.

Token policy. The bearer token is a secret, so it is written ONLY into
user-level files under $HOME (``~/.claude.json``, ``~/.cursor/mcp.json``,
``~/.gemini/...``), which are forced to mode 0600 when they receive it. It is
NEVER written into a project-level file (``.mcp.json``, ``.cursor/mcp.json``,
``.agents/...``, ``.codex/...``): those are routinely committed. Where a client
needs a project-level entry, the entry is removed instead, or (Desktop) it uses
the connector, which reads the token from disk at run time.

Safety. Every file is backed up (timestamped copy under
``<CODEVIRA_HOME>/backups/client-configs/``) BEFORE it is written; the write is
atomic; the result is re-read and parsed; a file that does not parse is refused
untouched. All paths are resolved from HOME at call time, never at import.
A manifest (``<CODEVIRA_HOME>/daemon/client-configs.json``) records what was
changed so ``--no-daemon`` can restore the original bytes when the file has not
changed since, and otherwise revert only the entries we touched.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_server import ide_inject as _ide

CLIENTS = ("claude", "cursor", "antigravity", "claude_desktop")
_LABELS = {
    "claude": "Claude Code",
    "cursor": "Cursor",
    "antigravity": "Antigravity",
    "claude_desktop": "Claude Desktop",
}
_SECRET_RE = re.compile(r"(Bearer )\S+")


class ConfigRefused(Exception):
    """A config file we will not touch (unreadable / unexpected shape)."""


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _ours(key: str) -> bool:
    return key == "codevira" or key.startswith("codevira-")


def _is_daemon_form(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    url = entry.get("url") or entry.get("serverUrl")
    if (
        isinstance(url, str)
        and url.startswith("http://127.0.0.1:")
        and url.rstrip("/").endswith("/mcp")
    ):
        return True
    args = entry.get("args")
    return isinstance(args, list) and "connect" in args and "--project" in args


def _entry_project(entry: Any) -> str | None:
    """The project a codevira entry (either form) is pinned to, if any."""
    if not isinstance(entry, dict):
        return None
    hdrs = entry.get("headers")
    if isinstance(hdrs, dict):
        v = hdrs.get("X-Codevira-Project")
        if isinstance(v, str):
            return v
    args = entry.get("args")
    if isinstance(args, list):
        for flag in ("--project-dir", "--project"):
            if flag in args:
                i = args.index(flag)
                if i + 1 < len(args):
                    return str(args[i + 1])
    cwd = entry.get("cwd")
    return cwd if isinstance(cwd, str) else None


def _same_path(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return a == b


def _redact(obj: Any) -> Any:
    if isinstance(obj, str):
        return _SECRET_RE.sub(r"\1***", obj)
    if isinstance(obj, dict):
        return {k: _redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _home_dir() -> Path:
    from mcp_server.paths import get_global_home

    return get_global_home()


def _manifest_path() -> Path:
    return _home_dir() / "daemon" / "client-configs.json"


def _backup_dir() -> Path:
    return _home_dir() / "backups" / "client-configs"


def _load_manifest() -> dict:
    try:
        m = json.loads(_manifest_path().read_text(encoding="utf-8"))
        if isinstance(m, dict) and isinstance(m.get("files"), dict):
            return m
    except (OSError, ValueError):
        pass
    return {"files": {}}


def _save_manifest(m: dict) -> None:
    from mcp_server.storage.atomic import atomic_write_text

    p = _manifest_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(m, indent=2) + "\n", mode=0o600)


def _read_strict(path: Path) -> tuple[dict | None, bytes | None]:
    """(data, raw). ``(None, None)`` = file absent. Raises ConfigRefused if the
    file exists but is not a JSON object — we never write over such a file."""
    if not path.exists():
        return None, None
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigRefused(f"cannot read {path}: {e}") from e
    if not raw.strip():
        return {}, raw
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ConfigRefused(f"{path} is not valid JSON ({e}); left untouched") from e
    if not isinstance(data, dict):
        raise ConfigRefused(f"{path} is not a JSON object; left untouched")
    return data, raw


def _render(data: dict, raw: bytes | None) -> str:
    text = json.dumps(data, indent=2, ensure_ascii=False)
    if raw is None or raw.endswith(b"\n"):
        text += "\n"
    return text


def _servers(data: dict, where: str | None, *, create: bool) -> dict | None:
    """The mcpServers map at ``where`` (None = top level, else a project root)."""
    if where is None:
        holder = data
    else:
        projects = data.get("projects")
        if not isinstance(projects, dict):
            if not create:
                return None
            projects = data.setdefault("projects", {})
        holder = projects.get(where)
        if not isinstance(holder, dict):
            if not create:
                return None
            holder = projects.setdefault(where, {})
    m = holder.get("mcpServers")
    if not isinstance(m, dict):
        if not create:
            return None
        m = holder.setdefault("mcpServers", {})
    return m


def _put(
    data: dict,
    where: str | None,
    key: str,
    new: dict | None,
    project: str | None,
) -> list[dict]:
    """Set (or delete, ``new=None``) one entry and describe the change."""
    m = _servers(data, where, create=new is not None)
    cur = m.get(key) if m is not None else None
    if cur == new:
        return []
    if new is None:
        assert m is not None
        del m[key]
    else:
        assert m is not None
        m[key] = new
    return [
        {
            "project": project,
            "where": where,
            "key": key,
            "original": copy.deepcopy(cur),
            "new": copy.deepcopy(new),
        }
    ]


# ---------------------------------------------------------------------------
# context + entry builders
# ---------------------------------------------------------------------------


@dataclass
class Ctx:
    url: str
    token: str
    cmd_path: str
    python_exe: str

    def headers(self, project_value: str) -> dict:
        return {
            "Authorization": f"Bearer {self.token}",
            "X-Codevira-Project": project_value,
        }

    def claude_code(self, root: str) -> dict:
        return {"type": "http", "url": self.url, "headers": self.headers(root)}

    def cursor(self) -> dict:
        return {"url": self.url, "headers": self.headers("${workspaceFolder}")}

    def antigravity(self, root: str) -> dict:
        return {"serverUrl": self.url, "headers": self.headers(root)}

    def desktop(self, root: str) -> dict:
        pre = [] if self.cmd_path != self.python_exe else ["-m", "mcp_server"]
        return {
            "command": self.cmd_path,
            "args": [*pre, "connect", "--project", root],
            "env": {"CODEVIRA_IDE": "claude_desktop"},
        }

    # stdio forms used when --no-daemon has no recorded original to restore
    def stdio(self, root: str, ide: str) -> dict:
        from mcp_server.register_all import _named_entry

        return _named_entry(self.cmd_path, self.python_exe, root, ide)


def _antigravity_key(root: str) -> str:
    # Same sanitising as ide_inject._inject_antigravity (kept in step by a test).
    safe = re.sub(r"[^a-z0-9-]", "-", Path(root).name.lower())
    safe = re.sub(r"-{2,}", "-", safe).strip("-")
    return f"codevira-{safe}"


# ---------------------------------------------------------------------------
# surfaces: (client, file, editors)
# ---------------------------------------------------------------------------


@dataclass
class Surface:
    client: str
    path: Path
    project: str | None  # None = shared by every project (Cursor global)
    apply: Callable[[dict], list[dict]]
    revert_fallback: Callable[[dict], list[dict]]
    carries_token: bool = False
    project_level: bool = False
    requested_by: str = ""  # the project whose setup asked for this surface


def _peek(path: Path) -> dict:
    try:
        d, _ = _read_strict(path)
        return d or {}
    except ConfigRefused:
        return {}


def _claude_surfaces(root: str, ctx: Ctx) -> list[Surface]:
    cfg = _ide._claude_global_config_path()
    mcp_json = _ide._claude_config_path(Path(root))

    # Entry name stays what the client already has, so tool names and any
    # permission allow-lists keep matching.
    data = _peek(cfg)
    where = root
    for proj in data.get("projects") or {}:
        if _same_path(proj, root):
            where = proj
            break
    scoped = _servers(data, where, create=False) or {}
    existing = [k for k in scoped if _ours(k)]
    in_mcp_json = [k for k in (_peek(mcp_json).get("mcpServers") or {}) if _ours(k)]
    from mcp_server.register_all import slug

    name = (existing or in_mcp_json or [slug(root)])[0]

    def apply(d: dict) -> list[dict]:
        ch: list[dict] = []
        m = _servers(d, where, create=False) or {}
        for k in [k for k in m if _ours(k) and k != name]:
            ch += _put(d, where, k, None, root)
        ch += _put(d, where, name, ctx.claude_code(root), root)
        return ch

    def revert(d: dict) -> list[dict]:
        ch: list[dict] = []
        m = _servers(d, where, create=False) or {}
        for k in [k for k, v in m.items() if _ours(k) and _is_daemon_form(v)]:
            ch += _put(d, where, k, ctx.stdio(root, "claude_code"), root)
        return ch

    def strip(d: dict) -> list[dict]:
        ch: list[dict] = []
        m = _servers(d, None, create=False) or {}
        for k in [k for k, v in m.items() if _ours(k) and not _is_daemon_form(v)]:
            ch += _put(d, None, k, None, root)
        return ch

    return [
        Surface("claude", cfg, root, apply, revert, carries_token=True),
        Surface("claude", mcp_json, root, strip, lambda d: [], project_level=True),
    ]


def _cursor_surfaces(root: str, ctx: Ctx) -> list[Surface]:
    def apply(d: dict) -> list[dict]:
        return _put(d, None, "codevira", ctx.cursor(), None)

    def revert(d: dict) -> list[dict]:
        m = _servers(d, None, create=False) or {}
        if _is_daemon_form(m.get("codevira")):
            return _put(d, None, "codevira", ctx.stdio(root, "cursor"), None)
        return []

    def strip(d: dict) -> list[dict]:
        ch: list[dict] = []
        m = _servers(d, None, create=False) or {}
        for k in [k for k, v in m.items() if _ours(k) and not _is_daemon_form(v)]:
            ch += _put(d, None, k, None, root)
        return ch

    return [
        Surface(
            "cursor",
            _ide._cursor_global_config_path(),
            None,
            apply,
            revert,
            carries_token=True,
        ),
        Surface(
            "cursor",
            _ide._cursor_config_path(Path(root)),
            root,
            strip,
            lambda d: [],
            project_level=True,
        ),
    ]


def _pinned_key(servers: dict, root: str, default: str) -> str:
    for k, v in servers.items():
        if _ours(k):
            p = _entry_project(v)
            if p is not None and _same_path(p, root):
                return k
    return default


def _antigravity_surfaces(root: str, ctx: Ctx) -> list[Surface]:
    out = []
    for path in _ide._antigravity_write_targets():
        name = _pinned_key(
            _peek(path).get("mcpServers") or {}, root, _antigravity_key(root)
        )

        def apply(d: dict, name: str = name) -> list[dict]:
            return _put(d, None, name, ctx.antigravity(root), root)

        def revert(d: dict, name: str = name) -> list[dict]:
            m = _servers(d, None, create=False) or {}
            if _is_daemon_form(m.get(name)):
                new = {
                    "$typeName": "exa.cascade_plugins_pb.CascadePluginCommandTemplate",
                    **ctx.stdio(root, "antigravity"),
                }
                new.pop("type", None)
                return _put(d, None, name, new, root)
            return []

        out.append(
            Surface("antigravity", path, root, apply, revert, carries_token=True)
        )
    return out


def _desktop_surfaces(root: str, ctx: Ctx) -> list[Surface]:
    from mcp_server.register_all import slug

    path = _ide._claude_desktop_config_path()
    name = _pinned_key(_peek(path).get("mcpServers") or {}, root, slug(root))

    def apply(d: dict) -> list[dict]:
        return _put(d, None, name, ctx.desktop(root), root)

    def revert(d: dict) -> list[dict]:
        m = _servers(d, None, create=False) or {}
        if _is_daemon_form(m.get(name)):
            new = _ide._build_server_config(
                ctx.cmd_path, ctx.python_exe, Path(root), use_cwd=False
            )
            new["env"] = {"CODEVIRA_IDE": "claude_desktop"}
            return _put(d, None, name, new, root)
        return []

    return [Surface("claude_desktop", path, root, apply, revert)]


_BUILDERS = {
    "claude": _claude_surfaces,
    "cursor": _cursor_surfaces,
    "antigravity": _antigravity_surfaces,
    "claude_desktop": _desktop_surfaces,
}


# ---------------------------------------------------------------------------
# applying
# ---------------------------------------------------------------------------


@dataclass
class FileResult:
    client: str
    path: Path
    status: str  # written | planned | unchanged | refused | failed | skipped
    detail: str = ""
    backup: str | None = None
    changes: list[dict] = field(default_factory=list)


def _backup_file(path: Path) -> Path:
    d = _backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns() % 10**9:09d}"
    flat = str(path).strip("/").replace("/", "_").replace("\\", "_").replace(":", "")
    dest = d / f"{stamp}__{flat}"
    shutil.copy2(path, dest)
    if _sha(dest.read_bytes()) != _sha(path.read_bytes()):
        raise OSError("backup copy does not match the original")
    return dest


def _write_atomic(path: Path, text: str, mode: int | None) -> None:
    from mcp_server.storage.atomic import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text, mode=mode)


def _file_mode(path: Path, token: bool) -> int | None:
    if token:
        return 0o600
    try:
        return path.stat().st_mode & 0o777
    except OSError:
        return None


def _group(surfaces: list[Surface]) -> dict[Path, list[Surface]]:
    g: dict[Path, list[Surface]] = {}
    for s in surfaces:
        g.setdefault(s.path, []).append(s)
    return g


def _apply_files(
    groups: dict[Path, list[Surface]],
    action: Callable[[Surface, dict], list[dict]],
    *,
    dry_run: bool,
    record: bool,
) -> list[FileResult]:
    results: list[FileResult] = []
    manifest = _load_manifest() if record and not dry_run else None
    for path, surfs in groups.items():
        client = surfs[0].client
        try:
            data, raw = _read_strict(path)
        except ConfigRefused as e:
            results.append(FileResult(client, path, "refused", str(e)))
            continue
        work = copy.deepcopy(data) if data is not None else {}
        changes: list[dict] = []
        for s in surfs:
            changes += action(s, work)
        if not changes:
            if manifest is not None and manifest["files"].get(str(path)):
                # Already in the wanted form: still remember who relies on it
                # (a shared Cursor entry must outlive any one project's revert).
                last = manifest["files"][str(path)][-1]
                last["projects"] = sorted(
                    set(last["projects"]) | {s.requested_by for s in surfs}
                )
            results.append(FileResult(client, path, "unchanged"))
            continue
        token = any(s.carries_token for s in surfs) and record
        text = _render(work, raw)
        if dry_run:
            results.append(FileResult(client, path, "planned", changes=changes))
            continue
        backup: Path | None = None
        try:
            if path.is_file():
                backup = _backup_file(path)
            _write_atomic(path, text, _file_mode(path, token))
            if json.loads(path.read_text(encoding="utf-8")) != work:
                raise OSError("post-write verification failed")
        except (OSError, ValueError) as e:
            if backup is not None:
                shutil.copy2(backup, path)
            results.append(FileResult(client, path, "failed", str(e)))
            continue
        if manifest is not None:
            manifest["files"].setdefault(str(path), []).append(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "backup": str(backup) if backup else None,
                    "post_sha": _sha(path.read_bytes()),
                    "projects": sorted({s.requested_by for s in surfs}),
                    "reverted": [],
                    "changes": changes,
                }
            )
        results.append(
            FileResult(
                client,
                path,
                "written",
                backup=str(backup) if backup else None,
                changes=changes,
            )
        )
    if manifest is not None:
        _save_manifest(manifest)
    return results


# ---------------------------------------------------------------------------
# public operations
# ---------------------------------------------------------------------------


def _build_ctx(dry_run: bool) -> Ctx:
    from mcp_server import daemon_client

    token = daemon_client.read_token(create=not dry_run) or "<token>"
    cmd_path, python_exe = _ide._resolve_command()
    return Ctx(daemon_client.daemon_url(), token, cmd_path, python_exe)


def _selected_clients(
    root: Path, only: tuple[str, ...] | None, force: bool
) -> tuple[list[str], list[str]]:
    detected = set(_ide.detect_installed_ides(root))
    want = [c for c in CLIENTS if (only is None or c in only)]
    use = [c for c in want if c in detected or (force and only and c in only)]
    skipped = [c for c in want if c not in use]
    return use, skipped


def registered_projects() -> list[str]:
    """Projects that already have a codevira registration (for --all-projects).

    Deliberately NOT a filesystem scan: these are exactly the projects the user
    has already set up, so the set is predictable and cheap.
    """
    from mcp_server.paths import is_invalid_project_root
    from mcp_server.register_all import _antigravity_registered_paths, _registered_paths

    found: set[str] = set()
    try:
        found |= _registered_paths(_peek(_ide._claude_global_config_path()))
        found |= _antigravity_registered_paths()
    except Exception:
        pass
    return sorted(
        p
        for p in found
        if Path(p).is_dir() and is_invalid_project_root(Path(p)) is None
    )


def enable_daemon(
    projects: list[Path],
    *,
    only: tuple[str, ...] | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> tuple[list[FileResult], list[str]]:
    ctx = _build_ctx(dry_run)
    surfaces: list[Surface] = []
    notes: list[str] = []
    for proj in projects:
        root = str(proj.resolve())
        use, skipped = _selected_clients(proj, only, force)
        for c in skipped:
            notes.append(f"{_LABELS[c]}: not installed, skipped ({root})")
        for c in use:
            built = _BUILDERS[c](root, ctx)
            for s in built:
                s.requested_by = root
            surfaces += built
    # A project-level surface only matters when it already exists.
    surfaces = [s for s in surfaces if not s.project_level or s.path.exists()]
    results = _apply_files(
        _group(surfaces), lambda s, d: s.apply(d), dry_run=dry_run, record=True
    )
    return results, notes


def disable_daemon(
    projects: list[Path],
    *,
    only: tuple[str, ...] | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> tuple[list[FileResult], list[str]]:
    ctx = _build_ctx(True)  # reverting never needs (or creates) a token
    roots = [str(p.resolve()) for p in projects]
    manifest = _load_manifest()
    results: list[FileResult] = []
    notes: list[str] = []

    surfaces: list[Surface] = []
    for proj in projects:
        root = str(proj.resolve())
        use, skipped = _selected_clients(proj, only, force)
        for c in skipped:
            notes.append(f"{_LABELS[c]}: not installed, skipped ({root})")
        for c in use:
            built = _BUILDERS[c](root, ctx)
            for s in built:
                s.requested_by = root
            surfaces += built
    groups = _group(surfaces)

    # Files we changed earlier but whose client is not (or no longer) selected
    # are left alone; only selected files are reverted.
    for path, surfs in groups.items():
        recs = [
            r
            for r in manifest["files"].get(str(path), [])
            if set(r["projects"]) & set(roots)
            and not set(r["projects"]) <= set(r["reverted"])
        ]
        client = surfs[0].client
        try:
            data, raw = _read_strict(path)
        except ConfigRefused as e:
            results.append(FileResult(client, path, "refused", str(e)))
            continue
        if data is None and not recs:
            results.append(FileResult(client, path, "unchanged"))
            continue

        all_recs = manifest["files"].get(str(path), [])
        last = all_recs[-1] if all_recs else None
        exact = (
            last is not None
            and last in recs
            and raw is not None
            and _sha(raw) == last["post_sha"]
            and set(last["projects"]) - set(last["reverted"]) <= set(roots)
            and (last["backup"] is None or Path(last["backup"]).is_file())
        )
        if exact:
            assert last is not None
            if dry_run:
                results.append(
                    FileResult(client, path, "planned", "restore original file")
                )
                continue
            try:
                if last["backup"] is None:
                    path.unlink()
                else:
                    _backup_file(path)  # keep the daemon-form copy too
                    shutil.copy2(last["backup"], path)
                    json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                results.append(FileResult(client, path, "failed", str(e)))
                continue
            last["reverted"] = sorted(set(last["reverted"]) | set(last["projects"]))
            results.append(
                FileResult(client, path, "written", "restored original file")
            )
            continue

        # Not byte-identical to what we wrote (or no record): revert entries only.
        def action(
            s: Surface, d: dict, recs: list[dict] = recs, path: Path = path
        ) -> list[dict]:
            ch: list[dict] = []
            for r in recs:
                for c in reversed(r["changes"]):
                    if c["project"] != s.project:
                        continue
                    if c["project"] is None and _other_projects_active(
                        manifest, path, roots
                    ):
                        continue  # shared Cursor entry still serves other projects
                    cur = (_servers(d, c["where"], create=False) or {}).get(c["key"])
                    if c["new"] is None:
                        if cur is None and c["original"] is not None:
                            ch += _put(
                                d, c["where"], c["key"], c["original"], c["project"]
                            )
                    elif cur == c["new"] or _is_daemon_form(cur):
                        ch += _put(d, c["where"], c["key"], c["original"], c["project"])
            # No record at all (manifest lost): rewrite stdio entries instead.
            return ch if recs else s.revert_fallback(d)

        res = _apply_files({path: surfs}, action, dry_run=dry_run, record=False)
        for r in res:
            if r.status in ("written", "unchanged") and recs and not dry_run:
                for rec in recs:
                    rec["reverted"] = sorted(
                        set(rec["reverted"]) | (set(rec["projects"]) & set(roots))
                    )
                if r.status == "written":
                    r.detail = "reverted entries"
        results += res

    if not dry_run:
        _save_manifest(manifest)
    return results, notes


def _other_projects_active(manifest: dict, path: Path, reverting: list[str]) -> bool:
    for r in manifest["files"].get(str(path), []):
        if set(r["projects"]) - set(r["reverted"]) - set(reverting):
            return True
    return False


# ---------------------------------------------------------------------------
# CLI entry
# ---------------------------------------------------------------------------


def _describe(c: dict) -> str:
    where = "top-level" if c["where"] is None else f"projects[{c['where']}]"
    if c["new"] is None:
        return f"remove {where}.mcpServers.{c['key']}"
    verb = "add" if c["original"] is None else "replace"
    return (
        f"{verb} {where}.mcpServers.{c['key']} = "
        f"{json.dumps(_redact(c['new']), sort_keys=True)}"
    )


def cmd_setup_daemon(
    *,
    enable: bool,
    dry_run: bool = False,
    only_ides: tuple[str, ...] | None = None,
    force: bool = False,
    all_projects: bool = False,
) -> int:
    """`codevira setup --daemon` / `--no-daemon`. Exit 0 ok, 1 bad project, 2 partial."""
    from mcp_server.paths import get_project_root, is_invalid_project_root

    if only_ides:
        bad = [i for i in only_ides if i not in CLIENTS]
        if bad:
            print(
                f"Error: --ide {', '.join(bad)} is not supported with --daemon. "
                f"Valid: {', '.join(CLIENTS)}.",
                file=sys.stderr,
            )
            return 1

    if all_projects:
        projects = [Path(p) for p in registered_projects()]
        if not projects:
            print("No registered codevira projects found; nothing to do.")
            return 0
    else:
        root = get_project_root()
        problem = is_invalid_project_root(root)
        if problem:
            print(f"Error: {problem}", file=sys.stderr)
            print(
                "  -> cd into your project directory first, then re-run.",
                file=sys.stderr,
            )
            return 1
        projects = [root]

    fn = enable_daemon if enable else disable_daemon
    results, notes = fn(projects, only=only_ides, force=force, dry_run=dry_run)

    mode = "daemon" if enable else "stdio"
    print(
        f"codevira setup --{'daemon' if enable else 'no-daemon'}"
        f"{' (dry run)' if dry_run else ''}: {len(projects)} project(s) -> {mode}"
    )
    for n in notes:
        print(f"  - {n}")
    n_bad = 0
    for r in results:
        if r.status in ("refused", "failed"):
            n_bad += 1
        tail = f" [{r.detail}]" if r.detail else ""
        print(f"  {r.status:9} {_LABELS[r.client]}: {r.path}{tail}")
        if r.backup:
            print(f"            backup: {r.backup}")
        if dry_run or r.status == "written":
            for c in r.changes:
                print(f"            {_describe(c)}")
    if not results:
        print("  (no supported AI tool detected; nothing to change)")

    if enable and not dry_run and any(r.status == "written" for r in results):
        from mcp_server.daemon_client import ensure_running

        if not ensure_running():
            print(
                "WARNING: the daemon is not running. Start it with "
                "`codevira daemon run` (clients cannot reach it until then).",
                file=sys.stderr,
            )
    if dry_run:
        print("(dry run) nothing written.")
    elif any(r.status == "written" for r in results):
        print("Restart each AI tool so it re-reads its MCP config.")
    return 2 if n_bad else 0
