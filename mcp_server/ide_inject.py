"""
ide_inject.py — Auto-detect installed AI tools and inject MCP configuration.

Detects Claude Code, Claude Desktop, Cursor, and Google Antigravity,
then writes the correct MCP server config to each tool's settings file.
Non-destructive merge: only touches the 'codevira' entry, preserves everything else.

v1.6 additions:
  - Claude Desktop support (stdio-only, requires full binary path + --project-dir)
  - Global mode: inject once with no project path, works for every project
  - HTTP URL injection for Claude Code CLI
  - Windows cross-platform fix for sysconfig path resolution
  - Antigravity server name sanitization (handles special chars)
"""

from __future__ import annotations

from mcp_server._textenc import read_config_text
import contextlib
import contextvars
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path

from mcp_server.storage.atomic import replace_with_retry

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# IDE detection
# ---------------------------------------------------------------------------


def detect_installed_ides(project_root: Path) -> list[str]:
    """Detect which AI coding tools are installed.

    Returns a list of stable string keys identifying each detected
    tool. Keys are consumed by the setup wizard and the doctor.
    Keep additions backward-compatible — existing keys must keep
    their meaning.

    Tier 1 (have specific MCP-config path support): claude,
    claude_desktop, cursor, antigravity.

    Tier 2 (AGENTS.md-style integration, no MCP-config injection):
    codex, copilot.

    v3.0.0 detection hardening (2026-05-22+ audit):
    The detection rules below require STRONG signals (binary on PATH
    AND a config file/dir present) wherever possible. The v2.x version
    treated "directory exists at the expected path" as a sufficient
    signal — that produced false positives (stale dirs from previous
    installs, hand-created folders) and we configured IDEs the user
    didn't actually have. Now we cross-check.

    The ``continue`` and ``aider`` v2.x detections were also removed
    in this hardening pass — neither IDE has a configured-for-codevira
    integration path; their entries existed only as advisory listings.
    """
    found: list[str] = []

    # ---- Tier 1 (MCP config support) ----

    # Claude Code: must be installed (binary on PATH). The per-project
    # `.claude/` dir is NOT a reliable signal — many users create one
    # manually for IDE state without having installed Claude Code.
    if shutil.which("claude") is not None:
        found.append("claude")

    # Claude Desktop: require the config FILE to exist (not just the
    # parent dir), and parse as valid JSON. A stale install can leave
    # the directory but the file alone proves the app was set up.
    desktop_cfg = _claude_desktop_config_path()
    if _config_file_proves_install(desktop_cfg):
        found.append("claude_desktop")

    # Cursor: directory + (binary OR mcp.json config file). The
    # binary check is the strong signal; the mcp.json fallback
    # covers cases where the user installed Cursor via the .app
    # bundle and didn't add it to PATH.
    cursor_dir = Path.home() / ".cursor"
    if cursor_dir.is_dir() and (
        shutil.which("cursor") is not None or (cursor_dir / "mcp.json").is_file()
    ):
        found.append("cursor")

    # Google Antigravity 2.0: the MCP config lives in the shared
    # ~/.gemini/config/ dir and/or the per-app ~/.gemini/antigravity/ dir
    # (not the bare ~/.gemini/, which any Gemini-CLI install creates).
    # Detect either specific config file.
    if any(_config_file_proves_install(p) for p in _antigravity_config_candidates()):
        found.append("antigravity")

    # ---- Tier 2 (nudge-file integration only) ----

    # OpenAI Codex CLI: binary on PATH (strong) or AGENTS.md present
    # in the project root (the canonical Codex format).
    if shutil.which("codex") is not None:
        found.append("codex")
    elif (project_root / "AGENTS.md").is_file():
        # Weaker signal — AGENTS.md alone doesn't prove Codex is
        # installed, but it's the standard integration point. Mark
        # so the user can drop --ide codex if they don't have it.
        found.append("codex")

    # GitHub Copilot: any of three strong signals.
    if (project_root / ".github" / "copilot-instructions.md").is_file():
        found.append("copilot")
    elif _gh_copilot_extension_present():
        found.append("copilot")
    elif shutil.which("copilot") is not None:
        found.append("copilot")

    # v3.0.0 removed continue + aider detection: neither had a
    # codevira-configurable integration path; the keys only existed
    # so the setup wizard could print "detected" — pure noise.

    return found


def _is_valid_json(path: Path) -> bool:
    """True if ``path`` is a readable file whose contents parse as
    JSON. Used by the IDE detector to distinguish "the IDE was
    actually set up" from "an empty dir exists at the expected path."

    Best-effort: any read error or parse error returns False (we
    treat "we can't tell" as "not installed" rather than risk
    writing config for an absent IDE).

    NOTE: an EMPTY file is not valid JSON, so this returns False for one.
    Detection must not gate on this predicate alone — see
    :func:`_config_file_proves_install`.
    """
    try:
        import json

        json.loads(read_config_text(path))
        return True
    except Exception:  # noqa: BLE001
        return False


def _config_file_proves_install(path: Path) -> bool:
    """True if a config FILE at ``path`` proves its IDE is installed.

    Detection asks "did this app set itself up here?", and an app that created
    its own config file has already answered yes — **even while that file is
    still empty**. Antigravity ships a 0-byte
    ``~/.gemini/config/mcp_config.json`` until the first server is added, and
    gating detection on parseable JSON made an installed IDE invisible: plain
    ``codevira setup`` listed Claude Code / Claude Desktop / Codex and skipped
    Antigravity with no warning, so the only way in was the non-obvious
    ``setup --ide antigravity --force`` (4.0.1).

    A file whose contents are non-empty but UNPARSEABLE stays undetected: that
    is indistinguishable from some unrelated file sitting at the same path, and
    the deliberate v3.0.0 contract is to refuse rather than write config for an
    app that may be absent. That case is logged instead of passing silently.
    """
    if not path.is_file():
        return False
    try:
        text = read_config_text(path)
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Could not read IDE config %s: %s", path, exc)
        return False
    if not text.strip():
        return True  # created-but-empty: the app is here, it just has no servers yet
    if _is_valid_json(path):
        return True
    logger.warning(
        "IDE config %s exists but is not valid JSON — not treating that IDE as "
        "installed. Repair the file, or force setup with `--ide <name> --force`.",
        path,
    )
    return False


def _gh_copilot_extension_present() -> bool:
    """Return True if `gh extension list` indicates the Copilot
    extension is installed. Fast best-effort check — any error is
    treated as 'not installed'.
    """
    gh = shutil.which("gh")
    if gh is None:
        return False
    try:
        import subprocess

        result = subprocess.run(
            [gh, "extension", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
        return "copilot" in result.stdout.lower()
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Config file paths
# ---------------------------------------------------------------------------


def _claude_config_path(project_root: Path) -> Path:
    """Return the file Claude Code reads PROJECT-SCOPE ``mcpServers`` from.

    v2.0-rc.5 (Bug 16): same shape as Bug 6 at project scope. Pre-rc.5
    this returned ``<project>/.claude/settings.json`` — but Claude Code
    reads project-scope MCP from ``<project>/.mcp.json``. ``settings.json``
    is for project-scope hooks/permissions/env, NOT mcpServers.

    Confirmed via Claude Code docs: a committed ``.mcp.json`` is the
    canonical project-scope MCP mechanism. The user is prompted to
    trust it on first use of the project.
    """
    return project_root / ".mcp.json"


def _claude_global_config_path() -> Path:
    """Return the file Claude Code reads ``mcpServers`` from.

    User-scope MCP servers live in ``~/.claude.json`` (the JSON file at
    home root), NOT ``~/.claude/settings.json`` (which is for hooks /
    permissions / env). Confirmed via ``claude mcp list`` returning
    empty when the entry was in settings.json — Claude Code did not
    discover it. The 43KB ``~/.claude.json`` is the authoritative
    user-scope MCP config; we mutate it cooperatively (preserving all
    other top-level keys: oauthAccount, projects, telemetry, etc.).

    Caught in v2.0-rc.1 → rc.2 dogfood on Sachin's UDAP machine: setup
    looked successful but Claude Code didn't see codevira at all.
    """
    return Path.home() / ".claude.json"


def claude_project_key(project_root: Path | str) -> str:
    """The ``~/.claude.json`` ``projects`` key Claude Code looks a project up by.

    Claude Code keys a project by its working directory, spelled with forward
    slashes on Windows (``C:/DEVLOP/app``). An entry under the backslash
    spelling is never read: with Claude Code 2.1.319, ``claude mcp list`` run
    in the project reported no servers until the same entry moved to the
    forward-slash key. Elsewhere the path is the key as given.
    """
    key = str(project_root)
    return key.replace("\\", "/") if os.name == "nt" else key


def _claude_cli_path() -> str | None:
    """Return absolute path to the ``claude`` CLI binary if installed.

    Used to prefer ``claude mcp add --scope user codevira <path>`` over
    direct mutation of ~/.claude.json (43KB user state). Returns None
    if Claude Code CLI isn't installed (some users only run Claude
    Desktop) — caller falls back to direct merge.
    """
    return shutil.which("claude")


def _claude_desktop_config_path() -> Path:
    """Return the Claude Desktop config file path (platform-aware)."""
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude_desktop_config.json"
        )
    elif sys.platform == "win32":
        return _claude_desktop_windows_config_path()
    else:
        # Linux / other
        return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def _claude_desktop_windows_config_path() -> Path:
    r"""Pick the config the installed Windows build actually reads.

    The classic installer uses ``%APPDATA%\Claude``. The Microsoft Store build
    has used ``%LOCALAPPDATA%\Claude-Data\<package family>`` and, earlier, the
    package's private ``LocalCache``. A config the app already wrote always
    beats a folder it might write to.
    """
    name = "claude_desktop_config.json"
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    classic = appdata / "Claude" / name

    store = sorted(
        d for d in local.glob("Claude-Data/*") if "claude_" in d.name.lower()
    )
    written = [d / name for d in store if (d / name).is_file()]
    if written:
        return max(written, key=lambda p: p.stat().st_mtime)
    if classic.is_file():
        return classic
    if store:
        return store[0] / name
    for package in sorted(local.glob("Packages/*Claude_*/LocalCache/Roaming/Claude")):
        return package / name
    return classic


def _claude_desktop_write_targets() -> list[Path]:
    r"""Every Claude Desktop config to write, the one the app reads first.

    Windows can hold both the classic ``%APPDATA%\Claude`` config and a Store
    build's (after switching installers, or with both installed). Only the
    installed build's is read, and which one that is cannot be told from the
    files, so each config that already exists is written. Elsewhere, or when
    the config path was pointed somewhere else, there is one target.
    """
    primary = _claude_desktop_config_path()
    if sys.platform != "win32":
        return [primary]
    name = "claude_desktop_config.json"
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    standard = [
        *sorted(
            d / name for d in local.glob("Claude-Data/*") if "claude_" in d.name.lower()
        ),
        appdata / "Claude" / name,
        *sorted(
            d / name for d in local.glob("Packages/*Claude_*/LocalCache/Roaming/Claude")
        ),
    ]
    if primary not in standard:
        return [primary]
    return [primary, *(p for p in standard if p != primary and p.is_file())]


def _cursor_config_path(project_root: Path) -> Path:
    return project_root / ".cursor" / "mcp.json"


def _cursor_global_config_path() -> Path:
    return Path.home() / ".cursor" / "mcp.json"


def _windsurf_config_path(project_root: Path) -> Path:
    return project_root / ".windsurf" / "mcp.json"


def _windsurf_global_config_path() -> Path:
    """Return global Windsurf MCP config path."""
    if (Path.home() / ".codeium" / "windsurf").is_dir():
        return Path.home() / ".codeium" / "windsurf" / "mcp_config.json"
    return Path.home() / ".windsurf" / "mcp_config.json"


def _antigravity_config_candidates() -> list[Path]:
    """Antigravity 2.0 MCP-config locations, in priority order.

    Antigravity 2.0 unified configuration under the shared
    ``~/.gemini/config/`` directory (used across the Gemini CLI, the IDE
    and the SDK) while keeping a per-app ``~/.gemini/antigravity/`` file.
    Which one a given install reads can vary, so codevira reads from /
    writes to BOTH wherever they're present rather than guessing.
    """
    gemini = Path.home() / ".gemini"
    return [
        gemini / "config" / "mcp_config.json",  # 2.0 shared (CLI+IDE+SDK)
        gemini / "antigravity" / "mcp_config.json",  # per-app
    ]


def _antigravity_write_targets() -> list[Path]:
    """Config files to write codevira into.

    Every candidate whose parent directory already exists (so we only
    write where the user actually has that Antigravity surface); or, if
    none exist yet, the per-app path as the create target (preserves the
    pre-2.0 behavior of bootstrapping ``~/.gemini/antigravity/``).
    """
    candidates = _antigravity_config_candidates()
    targets = [p for p in candidates if p.parent.is_dir()]
    return targets or [candidates[-1]]


def _antigravity_config_path() -> Path:
    """Primary Antigravity write target (kept for callers needing one path)."""
    return _antigravity_write_targets()[0]


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


class ConfigUnreadableError(Exception):
    """An existing config file could not be parsed.

    Distinct from "file missing". Overwriting an unparseable file destroys
    whatever it really contained, so callers must NOT fall back to writing a
    fresh one — see ``_write_json_safe``'s clobber guard.
    """


def _read_json_safe(path: Path) -> dict:
    """Read a JSON file, returning {} if missing or empty.

    A file that EXISTS but does not parse returns {} for backwards
    compatibility, but ``_write_json_safe`` refuses to overwrite it — so a
    transiently-unparseable config can never be silently replaced by a
    one-key file. See ``ConfigUnreadableError``.
    """
    if not path.exists():
        return {}
    try:
        text = read_config_text(path)
    except (OSError, UnicodeDecodeError) as e:
        logger.warning("Could not read %s: %s", path, e)
        return {}
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        logger.warning("Could not parse %s: %s", path, e)
        return {}


def _write_json_safe(path: Path, data: dict) -> None:
    """Atomic write with verify-after-write.

    Why this matters (P3 atomic state mutations, 2026-05-17 hardening):
    1. **Unique tmp name** — was ``path.with_suffix(".tmp")`` which two
       concurrent processes (e.g. two codevira sessions running
       ``setup`` simultaneously) would collide on, producing a torn
       write and losing one process's intent.
    2. **fsync before rename** — without fsync, a power loss between
       rename and kernel buffer flush could leave the file pointing
       at unflushed pages with arbitrary contents. Sachin's earlier
       report of "Claude Desktop config got cleared once" matched
       exactly this race — rare but real.
    3. **Verify-after-write** — re-read the file post-rename and
       assert content matches; if mismatch, raise. Better to fail
       loudly than to leave the user with a silently corrupted config.
    """
    import os
    import tempfile

    # CLOBBER GUARD (v3.7.1): never overwrite a config that EXISTS but does not
    # parse. `_read_json_safe` returns {} for such a file, so without this guard
    # a caller merges its one key into {} and this write replaces the entire
    # file — destroying oauthAccount, the whole `projects` history, telemetry
    # and every other MCP server the user has. ~/.claude.json is ~43KB of state
    # we do not own. A parse failure is usually TRANSIENT (a concurrent write by
    # the IDE itself, a partial sync), so refusing is strictly safer than
    # "recreating fresh": the caller reports a soft failure and the user's file
    # survives untouched.
    if path.exists():
        try:
            existing_text = read_config_text(path)
        except UnicodeDecodeError as e:
            raise ConfigUnreadableError(
                f"refusing to overwrite {path}: it is not saved as UTF-8 ({e}). "
                f"Re-save it as UTF-8, then re-run."
            )
        except OSError:
            existing_text = ""
        if existing_text.strip():
            try:
                json.loads(existing_text)
            except json.JSONDecodeError as e:
                raise ConfigUnreadableError(
                    f"refusing to overwrite {path}: it exists but is not valid "
                    f"JSON ({e}). Codevira will not replace a config it cannot "
                    f"read — fix or move the file, then re-run."
                )

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + "\n"

    # Unique tempfile in the same directory as the target (so rename is
    # cross-device-safe — same filesystem).
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp = Path(tmp_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())  # force kernel pages to disk before rename
        replace_with_retry(tmp, path)  # atomic; waits out Windows handles
        # Verify-after-write: re-read and assert. If something else clobbered
        # the file between our rename and now, this catches it.
        try:
            roundtrip = json.loads(path.read_text(encoding="utf-8"))
            if roundtrip != data:
                raise RuntimeError(
                    f"_write_json_safe: post-write verify failed for {path} — "
                    f"on-disk content differs from intended payload (concurrent writer?)"
                )
        except (OSError, json.JSONDecodeError) as e:
            raise RuntimeError(
                f"_write_json_safe: post-write read failed for {path}: {e}"
            )
    except Exception:
        # P9 (graceful degradation): clean up tmp on any failure so we don't
        # litter the user's IDE config directory with .tmp orphans.
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


_ALLOW_STDIO_DOWNGRADE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "codevira_allow_stdio_downgrade", default=False
)


@contextlib.contextmanager
def allow_stdio_downgrade():
    """Let the stdio writers replace a shared-daemon entry (``--no-daemon``).

    Without this, no writer in this module may turn a daemon-form codevira
    entry back into a stdio one: once a project was switched to the shared
    daemon, re-running ``init`` / ``setup`` must not undo it.
    """
    tok = _ALLOW_STDIO_DOWNGRADE.set(True)
    try:
        yield
    finally:
        _ALLOW_STDIO_DOWNGRADE.reset(tok)


def is_daemon_form(entry: object) -> bool:
    """True for an entry that points at the shared daemon (http url, or the
    ``codevira connect --project`` bridge Claude Desktop uses)."""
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


def _would_downgrade(current: object, new: object) -> bool:
    """True when writing ``new`` over ``current`` would turn a daemon entry
    into a non-daemon one and nobody asked for that."""
    return (
        not _ALLOW_STDIO_DOWNGRADE.get()
        and is_daemon_form(current)
        and not is_daemon_form(new)
    )


def _merge_mcp_config(existing: dict, server_name: str, server_config: dict) -> dict:
    """Non-destructive merge: only touch the server_name entry.

    Never downgrades: an existing daemon-form entry is kept (see
    :func:`allow_stdio_downgrade`).
    """
    result = json.loads(json.dumps(existing))  # deep copy
    if "mcpServers" not in result:
        result["mcpServers"] = {}
    if _would_downgrade(result["mcpServers"].get(server_name), server_config):
        return result
    result["mcpServers"][server_name] = server_config
    return result


def _iter_mcp_server_maps(data: dict):
    """Yield every ``mcpServers`` dict inside an IDE config ``data``.

    Claude Code's ``~/.claude.json`` records MCP servers in TWO places:

      * the top-level ``mcpServers`` (user scope), and
      * ``projects[<path>].mcpServers`` (project scope) — one map per tracked
        project, where ``codevira setup`` writes the per-project
        ``codevira-<slug>`` entry pinned to ``--project-dir``.

    Every other IDE config (Cursor, Windsurf, Antigravity, ``.mcp.json``) is a
    flat file with only the top-level map and no ``projects`` key, so this
    yields just that one for them — making it the SINGLE source of truth for
    "where codevira MCP entries can live", safe for all callers.

    Yields the live dict objects: mutating a yielded map mutates ``data`` in
    place (callers delete keys through it, then persist ``data``).
    """
    top = data.get("mcpServers")
    if isinstance(top, dict):
        yield top
    projects = data.get("projects")
    if isinstance(projects, dict):
        for pdata in projects.values():
            if isinstance(pdata, dict):
                servers = pdata.get("mcpServers")
                if isinstance(servers, dict):
                    yield servers


def remove_codevira_from_config(
    config_path: Path, key_prefix: str = "codevira", *, keep_daemon: bool = False
) -> bool:
    """Remove all codevira entries from an IDE config file.

    Deletes keys from mcpServers that match `key_prefix` exactly or start
    with `key_prefix-` (for Antigravity per-project entries like codevira-udap).
    Sweeps BOTH the top-level ``mcpServers`` and every
    ``projects[<path>].mcpServers`` (Claude Code's per-project scope) — else
    uninstall leaves dangling per-project entries behind.

    ``keep_daemon=True`` leaves shared-daemon entries alone (the stale-entry
    cleanup must never take a project off the daemon).

    Returns True if any keys were removed, False if nothing to do.
    """
    if not config_path.exists():
        return False

    data = _read_json_safe(config_path)
    removed = False
    for servers in _iter_mcp_server_maps(data):
        for k in [
            k
            for k in servers
            if (k == key_prefix or k.startswith(f"{key_prefix}-"))
            and not (keep_daemon and is_daemon_form(servers[k]))
        ]:
            del servers[k]
            removed = True

    if removed:
        _write_json_safe(config_path, data)
    return removed


#: The codevira PreToolUse hook entry Antigravity's hooks.json needs. The
#: matcher is a REGEX over Antigravity's file-mutating tool names (from the
#: language_server binary); the hook command speaks Antigravity's stdout-JSON
#: decision protocol via ``codevira engine handle --ide antigravity``.
_ANTIGRAVITY_HOOK_NAME = "codevira-enforcement"
_ANTIGRAVITY_EDIT_MATCHER = (
    "write_to_file|replace_file_content|multi_replace_file_content"
    "|edit_file|create_file"
)


def _portable_hook_command(cmd_path: str) -> str:
    """Build the enforcement-hook command, preferring a PATH-relative form.

    ``.agents/hooks.json`` lives INSIDE the repo, so Antigravity treats it as
    workspace config a team may commit. Embedding an absolute path
    (``/Users/alice/.local/bin/codevira``) means every teammate — and the same
    user on another OS — inherits a hook pointing at one machine's home dir,
    silently breaking enforcement (D00011Y).

    So: if ``codevira`` resolves on PATH, emit the BARE command — portable
    across macOS / Linux / Windows and safe to commit. ``shutil.which`` also
    finds ``codevira.exe`` on Windows. Only when it is NOT on PATH do we fall
    back to the absolute path (or the ``python -m mcp_server`` fallback), which
    is machine-specific but at least works locally; that file is gitignored for
    this repo and regenerated by ``codevira init``.
    """
    suffix = "engine handle --ide antigravity PreToolUse"
    if shutil.which("codevira") is not None:
        return f"codevira {suffix}"
    # Not on PATH. If cmd_path is the Python-interpreter fallback, invoke the
    # module; otherwise the codevira binary directly. Quote for spaces in paths.
    # Split on BOTH separators: a Windows cmd_path may be generated on Windows
    # but this code (and its tests) also runs on posix, where Path.name would
    # not strip a backslash-delimited prefix.
    base = re.split(r"[\\/]", cmd_path)[-1].lower()
    if base.startswith("py"):
        return f'"{cmd_path}" -m mcp_server {suffix}'
    return f'"{cmd_path}" {suffix}'


def install_antigravity_enforcement_hook(
    project_root: Path, cmd_path: str
) -> str | None:
    """Write the codevira PreToolUse enforcement hook into ``.agents/hooks.json``.

    v3.7.1 fix D. Antigravity runs file-based hooks from
    ``<workspace>/.agents/hooks.json``; a PreToolUse hook can hard-block an
    edit by printing ``{"decision":"deny"}``. This installs a codevira entry
    that routes edit tools through the shared enforcement engine
    (``codevira engine handle --ide antigravity PreToolUse``), merging with any
    existing hooks the user already has. Idempotent. Returns the path written,
    or None on failure.
    """
    hooks_path = project_root / ".agents" / "hooks.json"
    try:
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        existing = _read_json_safe(hooks_path)
        if not isinstance(existing, dict):
            existing = {}
        existing[_ANTIGRAVITY_HOOK_NAME] = {
            "PreToolUse": [
                {
                    "matcher": _ANTIGRAVITY_EDIT_MATCHER,
                    "hooks": [
                        {
                            "type": "command",
                            "command": _portable_hook_command(cmd_path),
                            "timeout": 15,
                        }
                    ],
                }
            ]
        }
        _write_json_safe(hooks_path, existing)
        return str(hooks_path)
    except OSError as e:
        logger.warning("Could not install Antigravity enforcement hook: %s", e)
        return None


def remove_codevira_project_from_config(
    config_path: Path, project_root: Path, *, dry_run: bool = False
) -> list[str]:
    """Remove ONLY the codevira entries in ``config_path`` that bind to
    ``project_root`` via ``--project-dir <project_root>``.

    Unlike :func:`remove_codevira_from_config` (which strips every codevira
    key), this is project-scoped: the bare global ``codevira`` entry and every
    other project's ``codevira-<name>`` entry are left untouched. This is what
    ``codevira untrack <project>`` uses to prune a single project's entries
    (the per-project Antigravity entries fix B writes, AND the Claude Code
    ``projects[<path>].mcpServers`` entry setup writes) without disturbing the
    rest.

    Scans BOTH the top-level ``mcpServers`` and every ``projects[<path>].
    mcpServers`` map (via :func:`_iter_mcp_server_maps`) — an earlier revision
    saw only the top level, so untrack left the nested Claude Code project-scope
    entry dangling in ``~/.claude.json`` after the project's data dir was gone.

    Returns the list of removed server keys (computed even in ``dry_run``,
    but nothing is written then).
    """
    if not config_path.exists():
        return []
    data = _read_json_safe(config_path)

    def _norm(p: str | Path) -> str:
        try:
            return str(Path(p).resolve())
        except (OSError, RuntimeError, ValueError):
            return str(p)

    target = _norm(project_root)
    removed: list[str] = []
    # (server_map, key) pairs staged for deletion. Deferring the deletes lets a
    # dry_run compute the exact same result without mutating any map.
    to_delete: list[tuple[dict, str]] = []
    for servers in _iter_mcp_server_maps(data):
        for key in list(servers):
            if not (key == "codevira" or key.startswith("codevira-")):
                continue
            entry = servers[key]
            if not isinstance(entry, dict):
                continue
            args = entry.get("args", []) or []
            if "--project-dir" not in args:
                continue  # bare global entry — not project-scoped, leave it
            idx = args.index("--project-dir")
            if idx + 1 >= len(args):
                continue
            bound = args[idx + 1]
            if _norm(bound) == target or str(bound) == str(project_root):
                to_delete.append((servers, key))
                removed.append(key)

    if to_delete and not dry_run:
        for servers, key in to_delete:
            del servers[key]
        _write_json_safe(config_path, data)
    return removed


def _has_codevira_entry(config_path: Path) -> bool:
    """True if `config_path` has a `codevira` (or `codevira-*`) mcpServers key.

    Delegates to :func:`has_codevira_server` so the prefix rule has exactly
    one implementation. Three copies of it had drifted apart and one of the
    stale ones caused the wrong-project-binding guard to report clean on a
    real conflict.
    """
    if not config_path.exists():
        return False
    return has_codevira_server(_read_json_safe(config_path).get("mcpServers"))


def heal_stale_registration(
    project_root: Path, require_global: bool = False
) -> list[str]:
    """Remove the stale per-project `codevira` MCP entry a pre-3.7 `init` wrote.

    v3.7.0 switched to ONE user-scope registration. An existing per-project
    entry (in `<project>/.mcp.json`, `.cursor/mcp.json`, `.windsurf/mcp.json`)
    otherwise lingers alongside the new global one — a duplicate server, and its
    hardcoded ``--project-dir`` can even pin the server to one project regardless
    of the workspace. This surgically removes just the codevira key (atomic,
    every other mcpServers entry preserved).

    NON-ORPHANING: with ``require_global=True`` (the startup path), a per-project
    entry is removed ONLY when a global codevira entry already exists for that
    IDE — so a user who only ever had a per-project registration is never left
    with no server. ``require_global=False`` (the init path) is used right after
    we've written the global entry ourselves, so removal is unconditional.

    Returns the list of config files cleaned.
    """
    project_root = project_root.resolve()
    cleaned: list[str] = []
    targets = [
        (_claude_config_path(project_root), _claude_global_config_path()),
        (_cursor_config_path(project_root), _cursor_global_config_path()),
        (_windsurf_config_path(project_root), _windsurf_global_config_path()),
    ]
    for per_project, global_path in targets:
        if not _has_codevira_entry(per_project):
            continue
        if require_global and not _has_codevira_entry(global_path):
            continue  # never orphan a user whose only registration is per-project
        try:
            if remove_codevira_from_config(per_project, keep_daemon=True):
                cleaned.append(str(per_project))
        except Exception:
            pass  # best-effort; a heal failure must never break init/startup
    return cleaned


# ---------------------------------------------------------------------------
# Resolve the best command to run codevira
# ---------------------------------------------------------------------------


def _resolve_command() -> tuple[str, str]:
    """
    Returns (cmd_path, python_exe).
    cmd_path is the absolute path to codevira binary.
    python_exe is the Python interpreter that runs this process.

    Search order for the binary:
      1. shutil.which (works when ~/.local/bin is in PATH)
      2. pipx default venv location  ~/.local/pipx/venvs/codevira/bin/
      3. pip --user install location  ~/Library/Python/X.Y/bin/ (macOS) or %APPDATA% (Windows)
      4. Same bin dir as current Python interpreter
      5. Fallback: run as `python -m mcp_server` using current interpreter
    """
    python_exe = sys.executable

    # 1. Standard PATH lookup
    exe = shutil.which("codevira")
    if exe:
        return exe, python_exe

    # 2. pipx default venv
    pipx_bin = (
        Path.home() / ".local" / "pipx" / "venvs" / "codevira" / "bin" / "codevira"
    )
    if sys.platform == "win32":
        pipx_bin = (
            Path.home()
            / ".local"
            / "pipx"
            / "venvs"
            / "codevira"
            / "Scripts"
            / "codevira.exe"
        )
    if pipx_bin.exists():
        return str(pipx_bin), python_exe

    # 3. pip --user install location (cross-platform)
    try:
        import sysconfig

        if sys.platform == "win32":
            scripts_scheme = "nt_user"
        else:
            scripts_scheme = "posix_user"
        user_scripts = sysconfig.get_path("scripts", scripts_scheme)
        if user_scripts:
            suffix = ".exe" if sys.platform == "win32" else ""
            user_bin = Path(user_scripts) / f"codevira{suffix}"
            if user_bin.exists():
                return str(user_bin), python_exe
    except Exception:
        pass

    # 4. Same bin dir as current Python
    suffix = ".exe" if sys.platform == "win32" else ""
    sibling_bin = Path(python_exe).parent / f"codevira{suffix}"
    if sibling_bin.exists():
        return str(sibling_bin), python_exe

    # 5. Fallback: use current interpreter with -m flag (always works)
    return python_exe, python_exe


# ---------------------------------------------------------------------------
# Per-IDE injection (per-project mode)
# ---------------------------------------------------------------------------


def _build_server_config(
    cmd_path: str, python_exe: str, project_root: Path, use_cwd: bool = True
) -> dict:
    """
    Build the MCP server config dict for per-project mode.

    If cmd_path is the Python interpreter (fallback), use `-m mcp_server --project-dir`.
    If cmd_path is the codevira binary:
      - use_cwd=True:  {"command": ..., "args": [], "cwd": ...}
      - use_cwd=False: {"command": ..., "args": ["--project-dir", ...]}

    Prefer use_cwd=False for anything codevira registers. ``cwd`` sits at the
    BOTTOM of ``paths._resolve_project_root``'s chain, so a cwd-pinned server
    still runs the MCP roots handshake — and ``choose_binding`` rule 1 re-binds
    to the client's workspace root whenever that root is itself a codevira
    project, without consulting cwd. ``--project-dir`` is the only slot roots
    cannot outrank: ``server._bind_project_from_client_roots`` returns early on
    an explicit pin. That is the D000126 wrong-project bug, and until 4.0.1 the
    per-project Claude Code and Cursor writers were still on the losing side of
    it. No caller passes True any more; the branch stays for callers that
    genuinely want ambient binding.
    """
    is_python_fallback = cmd_path == python_exe

    if is_python_fallback:
        return {
            "command": cmd_path,
            "args": ["-m", "mcp_server", "--project-dir", str(project_root)],
        }

    if use_cwd:
        return {
            "command": cmd_path,
            "args": [],
            "cwd": str(project_root),
        }
    else:
        return {
            "command": cmd_path,
            "args": ["--project-dir", str(project_root)],
        }


def _build_global_server_config(cmd_path: str, python_exe: str) -> dict:
    """
    Build the MCP server config dict for global mode (v1.6).

    Global mode: no project path. The server binds from the client's MCP
    workspace roots (project_binding.py). Only Cursor gets this shape now;
    Claude Code, Claude Desktop and Antigravity are pinned per project with
    --project-dir, because the project is never guessed (D000126, D00014J).
    """
    is_python_fallback = cmd_path == python_exe
    if is_python_fallback:
        return {"command": cmd_path, "args": ["-m", "mcp_server"]}
    return {"command": cmd_path, "args": []}


def has_codevira_server(servers: object) -> bool:
    """True when this ``mcpServers`` mapping holds ANY codevira entry.

    4.0 bug fix. These call sites tested ``"codevira" in servers`` — an exact
    key match. ``register-all`` names entries after the project
    (``codevira-agent-mcp``, ``codevira-udap``, …) so one MCP exists per
    project, which means the exact match found NOTHING.

    The consequence was not cosmetic: ``check_claude_binding_conflict``
    fires only when a bare global entry coexists with scoped ones, so with
    ``scoped`` empty it reported "no conflicting registrations" while the
    exact conflict was present. The detector was blind to the entries the
    fixer creates — which is why wrong-project binding survived the v3.7.1
    work that was supposed to end it. Observed live: a session in
    ``agent-mcp`` wrote its decisions into ``Agentic/LH``.

    Mirrors the prefix rule ``_remove_codevira_entries`` already used a few
    hundred lines above; the two had simply drifted apart.
    """
    if not isinstance(servers, dict):
        return False
    return any(k == _CODEVIRA_KEY or k.startswith(f"{_CODEVIRA_KEY}-") for k in servers)


#: Server-key prefix. A bare ``codevira`` is the user-scope entry; anything
#: suffixed (``codevira-<project>``) is a per-project one.
_CODEVIRA_KEY = "codevira"


def claude_scoped_entries() -> list[str]:
    """Return project paths that have their OWN codevira entry in ~/.claude.json.

    Claude Code reads MCP servers from three surfaces: the top-level
    ``mcpServers`` (user scope), ``projects.<path>.mcpServers`` (project scope)
    and ``<project>/.mcp.json``. This reports the project-scope ones recorded in
    ``~/.claude.json`` only — use :func:`project_has_scoped_claude_entry` for a
    per-project answer, which also covers the ``.mcp.json`` surface.
    """
    data = _read_json_safe(_claude_global_config_path())
    out: list[str] = []
    for proj, pdata in (data.get("projects") or {}).items():
        if not isinstance(pdata, dict):
            continue
        if has_codevira_server(pdata.get("mcpServers")):
            out.append(proj)
    return out


def project_has_scoped_claude_entry(project_root: Path) -> bool:
    """True when THIS project already has its own codevira registration.

    Checks BOTH project-scope surfaces:
      * ``~/.claude.json`` → ``projects.<abs path>.mcpServers.codevira``
      * ``<project>/.mcp.json`` → ``mcpServers.codevira`` (what ``_inject_claude``
        writes — an earlier revision of this guard was blind to it)

    Used to decide whether adding a BARE global entry would be harmful. The
    question must be asked PER PROJECT: an earlier revision asked "does ANY
    project have a scoped entry?", so an unrelated project's entry suppressed
    registration for the project being initialized, leaving it with none.
    """
    try:
        root = str(Path(project_root).resolve())
    except Exception:  # noqa: BLE001
        root = str(project_root)

    data = _read_json_safe(_claude_global_config_path())
    for proj, pdata in (data.get("projects") or {}).items():
        if not isinstance(pdata, dict):
            continue
        servers = pdata.get("mcpServers")
        if not has_codevira_server(servers):
            continue
        try:
            if str(Path(proj).resolve()) == root:
                return True
        except Exception:  # noqa: BLE001
            if proj == root:
                return True

    mcp_json = _read_json_safe(_claude_config_path(Path(project_root)))
    servers = mcp_json.get("mcpServers")
    return has_codevira_server(servers)


def bare_global_claude_entry() -> dict | None:
    """Return the BARE (project-less) top-level codevira entry, if present.

    "Bare" = no ``--project-dir`` argument, so the server must guess the project
    from workspace roots / cwd. Harmless when it is the ONLY registration, but
    it out-ranks per-project entries — so when both exist, sessions bind to the
    wrong project's memory.
    """
    data = _read_json_safe(_claude_global_config_path())
    entry = (data.get("mcpServers") or {}).get("codevira")
    if not isinstance(entry, dict):
        return None
    args = entry.get("args") or []
    return entry if "--project-dir" not in args else None


def remove_bare_global_claude_entry(*, dry_run: bool = False) -> dict | None:
    """Remove the bare top-level codevira entry from ~/.claude.json.

    Returns the removed entry, or None if there was nothing to remove. Only ever
    removes a BARE entry — a global entry that pins ``--project-dir`` is a
    deliberate choice and is left alone.
    """
    entry = bare_global_claude_entry()
    if entry is None:
        return None
    if dry_run:
        return entry
    config_path = _claude_global_config_path()
    data = _read_json_safe(config_path)
    (data.get("mcpServers") or {}).pop("codevira", None)
    _write_json_safe(config_path, data)
    return entry


def _inject_claude(project_root: Path, cmd_path: str, python_exe: str) -> str | None:
    """Inject MCP config into Claude Code per-project settings."""
    config_path = _claude_config_path(project_root)
    existing = _read_json_safe(config_path)
    server_config = _build_server_config(
        cmd_path, python_exe, project_root, use_cwd=False
    )
    # v3.1.0 M1: stamp CODEVIRA_IDE so the spawned MCP server tags
    # every write with origin.ide="claude_code".
    server_config["env"] = {
        **(server_config.get("env") or {}),
        "CODEVIRA_IDE": "claude_code",
    }
    merged = _merge_mcp_config(existing, "codevira", server_config)
    _write_json_safe(config_path, merged)

    # NOTE (v3.7.1): an earlier revision of this fix ALSO deleted the bare
    # global entry here. That was wrong: the bare global entry is what serves
    # every OTHER project the user has, so removing it while initializing one
    # project silently un-registers codevira everywhere else. We only warn now;
    # `codevira doctor`'s claude_binding_conflict check surfaces the conflict,
    # and the user decides. Detection without collateral damage.
    try:
        if bare_global_claude_entry() is not None:
            logger.warning(
                "A BARE global 'codevira' entry exists in ~/.claude.json. It "
                "out-ranks this project-scoped registration, so sessions may "
                "bind to the wrong project. Run `codevira doctor` for details; "
                "remove it only if every project you use has its own entry."
            )
    except Exception:  # noqa: BLE001 — never let this check break injection
        pass
    return str(config_path)


def _inject_claude_desktop(
    project_root: Path, cmd_path: str, python_exe: str
) -> str | None:
    """Inject MCP config into Claude Desktop (stdio-only, requires full binary path).

    Claude Desktop:
      - Does NOT support the 'url' format — only 'command' + 'args'
      - Does NOT support 'cwd' — must use '--project-dir' arg
      - Requires the FULL absolute binary path (not just 'codevira')
    """
    targets = _claude_desktop_write_targets()

    # Always use --project-dir for Claude Desktop (no cwd support)
    server_config = _build_server_config(
        cmd_path, python_exe, project_root, use_cwd=False
    )
    # v3.1.0 M1: origin.ide stamp.
    server_config["env"] = {
        **(server_config.get("env") or {}),
        "CODEVIRA_IDE": "claude_desktop",
    }

    # 4.0 (D000131): Claude Desktop is NOT project-aware — it reads ONE global
    # config with no cwd. A bare "codevira" key means the SECOND project's setup
    # overwrites the first, so Desktop points every project at whichever was set
    # up last (the wrong-project memory bleed). Mint a named per-project entry,
    # exactly like _inject_antigravity does. Reuse register_all.slug so this key
    # is byte-identical to what `register-all` / `doctor --fix` write (no dup
    # keys). Lazy import: register_all imports ide_inject, so a top-level import
    # would be circular.
    from mcp_server.register_all import slug

    server_name = slug(str(project_root))
    for config_path in targets:
        merged = _merge_mcp_config(
            _read_json_safe(config_path), server_name, server_config
        )
        _write_json_safe(config_path, merged)
    return str(targets[0])


def _inject_cursor(project_root: Path, cmd_path: str, python_exe: str) -> str | None:
    """Inject MCP config into Cursor per-project settings."""
    config_path = _cursor_config_path(project_root)
    existing = _read_json_safe(config_path)
    server_config = _build_server_config(
        cmd_path, python_exe, project_root, use_cwd=False
    )
    # v3.1.0 M1: origin.ide stamp.
    server_config["env"] = {
        **(server_config.get("env") or {}),
        "CODEVIRA_IDE": "cursor",
    }
    merged = _merge_mcp_config(existing, "codevira", server_config)
    _write_json_safe(config_path, merged)
    return str(config_path)


def _inject_antigravity(
    project_root: Path, cmd_path: str, python_exe: str, project_name: str
) -> str | None:
    """Inject MCP config into Google Antigravity settings (global file, unique server name per project).

    Antigravity does not support 'cwd', so always use --project-dir args.
    """
    # Sanitize project name: lowercase, replace anything non-alphanumeric with hyphens
    safe_name = re.sub(r"[^a-z0-9-]", "-", project_name.lower())
    safe_name = re.sub(r"-{2,}", "-", safe_name).strip("-")
    server_name = f"codevira-{safe_name}"

    base_config = _build_server_config(
        cmd_path, python_exe, project_root, use_cwd=False
    )
    # v3.1.0 M1: origin.ide stamp.
    base_config["env"] = {
        **(base_config.get("env") or {}),
        "CODEVIRA_IDE": "antigravity",
    }
    server_config = {
        "$typeName": "exa.cascade_plugins_pb.CascadePluginCommandTemplate",
        **base_config,
    }

    # Antigravity 2.0: write into every config surface the user has
    # (shared ~/.gemini/config/ and/or per-app ~/.gemini/antigravity/).
    # v3.1.x: cross-target atomicity — snapshot pre-write, rollback on
    # any failure (see inject_global_antigravity for rationale).
    targets = _antigravity_write_targets()
    snapshots: list[tuple[Path, str | None]] = []
    written: list[Path] = []
    try:
        for config_path in targets:
            existing = _read_json_safe(config_path)
            merged = _merge_mcp_config(existing, server_name, server_config)
            snapshots.append(
                (
                    config_path,
                    config_path.read_text(encoding="utf-8")
                    if config_path.is_file()
                    else None,
                )
            )
            _write_json_safe(config_path, merged)
            written.append(config_path)
    except Exception:
        for p in written:
            orig = next((s for sp, s in snapshots if sp == p), None)
            try:
                if orig is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_text(orig, encoding="utf-8")
            except OSError:
                pass
        raise
    # v3.7.1 fix D: also install the PreToolUse enforcement hook so a
    # do_not_revert / policy block hard-stops edits in Antigravity (not just
    # advisory AGENTS.md). Best-effort — never fail the MCP registration on it.
    try:
        install_antigravity_enforcement_hook(project_root, cmd_path)
    except Exception:  # noqa: BLE001
        pass
    return "; ".join(str(p) for p in written) if written else None


# ---------------------------------------------------------------------------
# Global mode injection (v1.6) — one-time, no project path
# ---------------------------------------------------------------------------


def inject_global_claude_code(
    cmd_path: str, python_exe: str, project_root: Path | None = None
) -> str | None:
    """Inject global codevira config into Claude Code (``~/.claude.json``).

    Two-tier strategy:

      1. **Preferred** — shell out to ``claude mcp add --scope user
         codevira <cmd_path>``. Delegates the merge to the official
         Claude Code CLI, which owns ``~/.claude.json``'s file format.
         Safer than mutating 43KB of user state ourselves.

      2. **Fallback** — if ``claude`` CLI isn't on PATH or the
         subprocess fails, merge ``mcpServers.codevira`` into
         ``~/.claude.json`` directly via ``_read_json_safe`` /
         ``_write_json_safe`` (atomic via tempfile + os.replace,
         preserves every other top-level key).

    Returns the path of the file Claude Code now reads codevira from
    (always ``~/.claude.json`` regardless of which tier wrote it).
    """
    config_path = _claude_global_config_path()

    # v3.7.1 fix (D00011V): do NOT add a bare global entry when project-scoped
    # codevira entries already exist. The bare entry out-ranks them, so adding
    # it silently re-breaks project binding — and because every init re-ran this,
    # a user who deleted the bad entry by hand saw it reappear. Scoped wins.
    try:
        # The question must be asked PER PROJECT. An earlier revision asked
        # "does ANY project have a scoped entry?", so an unrelated project's
        # entry suppressed registration for the project being initialized —
        # which, combined with heal_stale_registration removing the project's
        # own .mcp.json entry, could leave it with NO registration at all while
        # init still printed success. Without a project to reason about we
        # cannot make that judgement, so we register normally.
        if project_root is not None and project_has_scoped_claude_entry(project_root):
            logger.info(
                "Skipping the bare global 'codevira' entry: %s already has its "
                "own project-scoped registration, and a bare entry would "
                "out-rank it (binding the session to the wrong project).",
                project_root,
            )
            # Return None — nothing was written. Returning a path made callers
            # report success for a registration that never happened.
            return None
    except Exception:  # noqa: BLE001 — never block registration on this check
        pass

    server_config = _build_global_server_config(cmd_path, python_exe)
    # v3.1.0 M1: origin.ide stamp (global Claude Code).
    server_config["env"] = {
        **(server_config.get("env") or {}),
        "CODEVIRA_IDE": "claude_code",
    }

    cli = _claude_cli_path()
    if cli is not None:
        # Prefer CLI shell-out — it knows the file format and handles
        # idempotency (re-adding overwrites the existing entry).
        if _claude_cli_add_codevira(cli, cmd_path, server_config):
            return str(config_path)
        # CLI failed (unsupported flag, version mismatch, perms, etc.)
        # Fall through to direct merge.

    # Fallback: direct cooperative merge of ~/.claude.json
    existing = _read_json_safe(config_path)
    merged = _merge_mcp_config(existing, "codevira", server_config)
    _write_json_safe(config_path, merged)
    return str(config_path)


def inject_scoped_claude_code(
    project_root: Path, cmd_path: str, python_exe: str
) -> str | None:
    """Register codevira for Claude Code as a PER-PROJECT, ``--project-dir``-pinned
    entry under ``~/.claude.json`` ``projects[<root>].mcpServers`` — and remove any
    bare / user-scope ``codevira`` entry.

    This is what makes ``codevira setup`` bind to the right project. The older
    :func:`inject_global_claude_code` wrote a BARE ``codevira`` entry (via
    ``claude mcp add --scope user``, args ``[]``) that resolves the project
    ambiently from cwd — the wrong-project bug D000126 ("a session in agent-mcp
    wrote its decisions into Agentic/LH"). A bare entry also OUT-RANKS scoped
    ones, so a single ``setup`` silently re-breaks a machine ``register-all``
    had fixed.

    Per-project + ``--project-dir`` is already how the Antigravity and Claude
    Desktop paths register (D00012C / v3.7.1 fix B); this brings Claude Code in
    line and REUSES ``register_all``'s entry builder so the two cannot drift.
    """
    from mcp_server.register_all import _named_entry, _same, slug

    config_path = _claude_global_config_path()

    # Best-effort: drop a user-scope bare entry a prior `setup` added via
    # `claude mcp add --scope user codevira`. The file-level strip below is the
    # backstop when the CLI isn't available.
    cli = _claude_cli_path()
    if cli is not None:
        try:
            import subprocess

            subprocess.run(
                [cli, "mcp", "remove", "--scope", "user", "codevira"],
                capture_output=True,
                timeout=10,
            )
        except Exception:  # noqa: BLE001 — never block registration on cleanup
            pass

    data = _read_json_safe(config_path)

    # 1. Strip any bare / user-scope codevira from the top-level map — it
    #    out-ranks the scoped entry and re-introduces the wrong-project bug.
    top = data.get("mcpServers")
    if isinstance(top, dict):
        for k in [
            k
            for k in top
            if (k == "codevira" or k.startswith("codevira-"))
            and not _would_downgrade(top[k], {})
        ]:
            top.pop(k, None)

    # 2. Write the pinned per-project entry (replacing any stale codevira* for
    #    this project). One MCP per project, hard-bound to its --project-dir.
    #    The entry goes under the key Claude Code reads (claude_project_key);
    #    codevira entries under any other spelling of this project's path
    #    (written before that fix) are invisible to Claude Code and removed.
    root = str(project_root)
    key = claude_project_key(root)
    projects = data.setdefault("projects", {})
    if not isinstance(projects.get(key), dict):
        projects[key] = {}
    if not isinstance(projects[key].get("mcpServers"), dict):
        projects[key]["mcpServers"] = {}
    maps = [
        pdata["mcpServers"]
        for p, pdata in projects.items()
        if (p == key or _same(p, root))
        and isinstance(pdata, dict)
        and isinstance(pdata.get("mcpServers"), dict)
    ]

    def _ours(k: str) -> bool:
        return k == "codevira" or k.startswith("codevira-")

    if any(_ours(k) and _would_downgrade(v, {}) for m in maps for k, v in m.items()):
        # Already on the shared daemon: keep it, write nothing.
        return str(config_path)
    for m in maps:
        for k in [k for k in m if _ours(k)]:
            m.pop(k, None)
    projects[key]["mcpServers"][slug(root)] = _named_entry(
        cmd_path, python_exe, root, "claude_code"
    )

    _write_json_safe(config_path, data)
    return str(config_path)


def _claude_cli_add_codevira(
    cli: str,
    cmd_path: str,
    server_config: dict,
) -> bool:
    """Run ``claude mcp add --scope user codevira <cmd_path>``.

    Returns True on success. Returns False on any failure (caller
    falls back to direct ~/.claude.json merge).

    Note: ``claude mcp add`` overwrites an existing entry with the
    same name silently, so it's safe to run repeatedly. We pass
    args separately if the server_config has any (e.g. python
    fallback path uses ``-m mcp_server``).
    """
    import subprocess

    # If we need to call as ``python -m mcp_server`` (fallback when
    # codevira binary not on PATH), append `-- -m mcp_server`. The
    # ``--`` separator tells claude CLI everything after is args to
    # the spawned MCP server, not flags to ``claude mcp add``.
    extra_args = list(server_config.get("args") or [])

    # v3.1.0 M1: forward CODEVIRA_IDE env into the CLI-driven install
    # so the `claude mcp add` write carries provenance too. Best-effort:
    # older claude versions without --env will fail this call; the
    # caller falls back to direct ~/.claude.json merge which sets env
    # the same way.
    env_pairs: list[str] = []
    for k, v in (server_config.get("env") or {}).items():
        env_pairs.extend(["--env", f"{k}={v}"])

    # IMPORTANT (arg order): the claude CLI's `-e, --env <env...>` is a
    # VARIADIC option — it greedily consumes every following non-flag token.
    # If `--env K=V` precedes the positional `name` / `commandOrUrl`, the CLI
    # swallows `codevira` and `<cmd_path>` as extra env values and dies with
    # "error: missing required argument 'name'" (observed on claude 2.1.x —
    # this is exactly why `codevira setup` failed to register Claude Code).
    # So the positionals MUST come first; the variadic `--env` goes last
    # (immediately before the `--` server-args separator, if any).
    cmd = [
        cli,
        "mcp",
        "add",
        "--scope",
        "user",
        "codevira",
        cmd_path,
        *env_pairs,
    ]
    if extra_args:
        cmd.extend(["--", *extra_args])

    try:
        # First, remove any existing entry to ensure a clean overwrite
        # (some claude versions error on duplicate add). Best-effort.
        subprocess.run(
            [cli, "mcp", "remove", "codevira", "-s", "user"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        # Now add fresh.
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if result.returncode != 0:
            logger.warning(
                "claude mcp add returned %d: %s",
                result.returncode,
                result.stderr.strip(),
            )
            return False
        return True
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        logger.warning("claude mcp add invocation failed: %s", exc)
        return False


def inject_global_claude_desktop(cmd_path: str, python_exe: str) -> str | None:
    """Inject codevira into Claude Desktop's ``claude_desktop_config.json``.

    Claude Desktop is detected separately from Claude Code (the CLI)
    and reads MCP server config from a different file managed by the
    desktop app itself — not ``~/.claude.json`` (CLI-scope) and not
    ``~/.claude/settings.json`` (CLI hooks/permissions).

    Constraints (from Claude Desktop docs):
      - stdio only (no HTTP url format)
      - no ``cwd`` field — must use ``--project-dir`` arg if scoping
      - requires the FULL absolute binary path

    For global mode here we use ``--project-dir`` set to the user's
    cwd at install time. The server still auto-detects the actual
    project from the spawning process's cwd at session start, so
    this default is largely cosmetic (and matches the behaviour of
    the per-project ``_inject_claude_desktop`` injector).

    Caught in v2.0-rc.1 → rc.2 dogfood: Claude Desktop was detected
    but ``_mcp_config_path_for()`` had no case for ``claude_desktop``,
    so the wizard silently skipped it.
    """
    targets = _claude_desktop_write_targets()

    is_python_fallback = cmd_path == python_exe
    # v3.1.0 M1: origin.ide stamp included in the literal so mypy
    # infers a wide-enough value type (env is a nested dict, not a
    # list[str]).
    if is_python_fallback:
        server_config = {
            "command": cmd_path,
            "args": ["-m", "mcp_server"],
            "env": {"CODEVIRA_IDE": "claude_desktop"},
        }
    else:
        server_config = {
            "command": cmd_path,
            "args": [],
            "env": {"CODEVIRA_IDE": "claude_desktop"},
        }

    for config_path in targets:
        merged = _merge_mcp_config(
            _read_json_safe(config_path), "codevira", server_config
        )
        _write_json_safe(config_path, merged)
    return str(targets[0])


def inject_global_cursor(cmd_path: str, python_exe: str) -> str | None:
    """Inject global codevira config into Cursor (~/.cursor/mcp.json)."""
    config_path = _cursor_global_config_path()
    existing = _read_json_safe(config_path)
    server_config = _build_global_server_config(cmd_path, python_exe)
    # v3.1.0 M1: origin.ide stamp.
    server_config["env"] = {
        **(server_config.get("env") or {}),
        "CODEVIRA_IDE": "cursor",
    }
    merged = _merge_mcp_config(existing, "codevira", server_config)
    _write_json_safe(config_path, merged)
    return str(config_path)


def inject_global_antigravity(cmd_path: str, python_exe: str) -> str | None:
    """Inject global codevira config into Google Antigravity.

    Uses a single 'codevira' entry with no project path.

    DEPRECATED (v3.7.1 fix B): DO NOT USE for the injection path. Antigravity
    has no `cwd` field and does not send MCP `roots` (confirmed against the
    shipped binary + official docs — D00011M / D00011N), so a project-less
    entry resolves the root to `/` and hits the forbidden-root guard — the
    server can't bind a project and every tool goes inert. The premise
    'Antigravity sets the working directory' is false. `inject_ide_config`
    and the setup wizard now write per-project `_inject_antigravity` entries
    instead. Retained only so existing origin-stamp / rollback unit tests keep
    exercising the multi-surface write helper.
    """
    base_config = _build_global_server_config(cmd_path, python_exe)
    # v3.1.0 M1: origin.ide stamp.
    base_config["env"] = {
        **(base_config.get("env") or {}),
        "CODEVIRA_IDE": "antigravity",
    }
    server_config = {
        "$typeName": "exa.cascade_plugins_pb.CascadePluginCommandTemplate",
        **base_config,
    }
    # Antigravity 2.0: write into every config surface the user has
    # (shared ~/.gemini/config/ and/or per-app ~/.gemini/antigravity/).
    # v3.1.x: snapshot each target's pre-write content; on any write
    # failure, restore the previously-written targets so the user never
    # ends up with one stamped config and one un-stamped (asymmetric
    # provenance breaks cross-IDE consensus).
    targets = _antigravity_write_targets()
    snapshots: list[tuple[Path, str | None]] = []
    written: list[Path] = []
    try:
        for config_path in targets:
            existing = _read_json_safe(config_path)
            merged = _merge_mcp_config(existing, "codevira", server_config)
            snapshots.append(
                (
                    config_path,
                    config_path.read_text(encoding="utf-8")
                    if config_path.is_file()
                    else None,
                )
            )
            _write_json_safe(config_path, merged)
            written.append(config_path)
    except Exception:
        for p in written:
            orig = next((s for sp, s in snapshots if sp == p), None)
            try:
                if orig is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_text(orig, encoding="utf-8")
            except OSError:
                pass
        raise
    return "; ".join(str(p) for p in written) if written else None


def inject_claude_http_url(url: str) -> str | None:
    """Inject HTTP URL config into Claude Code global settings.

    Only for Claude Code CLI — Cursor does not support URL format.
    Claude Desktop does not support URL format either (stdio only).

    Args:
        url: Full MCP URL e.g. 'https://localhost:7443/mcp'
    """
    config_path = _claude_global_config_path()
    existing = _read_json_safe(config_path)
    server_config = {"url": url}
    merged = _merge_mcp_config(existing, "codevira", server_config)
    _write_json_safe(config_path, merged)
    return str(config_path)


# ---------------------------------------------------------------------------
# Main orchestrators
# ---------------------------------------------------------------------------


def inject_ide_config(
    project_root: Path,
    project_name: str = "",
    global_mode: bool = False,
) -> dict[str, str]:
    """
    Detect installed AI tools and auto-inject MCP configuration.

    Args:
        project_root: Project directory (used in per-project mode).
        project_name: Display name for the project.
        global_mode: If True, inject global config (no project path) instead of
                     per-project config. Use for 'codevira register'.

    Returns:
        Dict of {ide_name: config_path_written} for each configured tool.
    """
    project_root = project_root.resolve()
    if not project_name:
        project_name = project_root.name

    cmd_path, python_exe = _resolve_command()
    ides = detect_installed_ides(project_root)
    results: dict[str, str] = {}

    for ide in ides:
        try:
            if global_mode:
                # Global mode: register once, works for every project
                if ide == "claude":
                    # Per-project + --project-dir (D000126 fix): a bare global
                    # entry out-ranks scoped ones and mis-binds the session.
                    path = inject_scoped_claude_code(project_root, cmd_path, python_exe)
                    if path:
                        results["Claude Code (per-project)"] = path
                elif ide == "cursor":
                    path = inject_global_cursor(cmd_path, python_exe)
                    if path:
                        results["Cursor (global)"] = path
                elif ide == "claude_desktop":
                    # Claude Desktop can't do project-agnostic config (no cwd,
                    # no workspace roots, no url). v3.7.0: rather than skip it
                    # (leaving the user with NO server), fall back to a
                    # per-project registration so it still works.
                    path = _inject_claude_desktop(project_root, cmd_path, python_exe)
                    if path:
                        results["Claude Desktop (per-project)"] = path
                elif ide == "antigravity":
                    # v3.7.1 fix B (corrects SB3): Antigravity CANNOT use a bare
                    # global 'codevira' entry. It has no `cwd` field and does
                    # not send MCP `roots` (confirmed against the shipped
                    # binary + official docs — D00011M / D00011N), so a
                    # project-less entry resolves the root to `/` and the
                    # forbidden-root guard refuses it (server now degrades to
                    # inert instead of crashing — fix A — but it is still
                    # useless). Only a per-project `--project-dir` entry works.
                    # The N-entries tradeoff SB3 worried about is handled by
                    # `codevira untrack` (fix C), which prunes stale entries.
                    path = _inject_antigravity(
                        project_root, cmd_path, python_exe, project_name
                    )
                    if path:
                        results["Antigravity"] = path
            else:
                # Per-project mode (existing behavior)
                if ide == "claude":
                    path = _inject_claude(project_root, cmd_path, python_exe)
                    if path:
                        results["Claude Code"] = path
                elif ide == "claude_desktop":
                    path = _inject_claude_desktop(project_root, cmd_path, python_exe)
                    if path:
                        results["Claude Desktop"] = path
                elif ide == "cursor":
                    path = _inject_cursor(project_root, cmd_path, python_exe)
                    if path:
                        results["Cursor"] = path
                elif ide == "antigravity":
                    path = _inject_antigravity(
                        project_root, cmd_path, python_exe, project_name
                    )
                    if path:
                        results["Antigravity"] = path

        except Exception as e:
            logger.warning("Failed to inject %s config: %s", ide, e)
            try:
                from mcp_server.crash_logger import log_crash

                log_crash(
                    e,
                    context=f"IDE config inject: {ide}",
                    project_path=str(project_root),
                )
            except Exception:
                pass

    return results
