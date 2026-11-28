# Antigravity troubleshooting

## Where Antigravity reads MCP config

Antigravity 2.0 may read either of two files, and `codevira setup` / `init`
write codevira into every one whose folder exists (or the per-app file if
neither does):

- `~/.gemini/config/mcp_config.json` (shared across the Gemini CLI, IDE and SDK)
- `~/.gemini/antigravity/mcp_config.json` (per-app)

Antigravity has no `cwd` field and does not send MCP workspace `roots`, so
codevira cannot learn the open project from it. That is why Antigravity always
gets **one named entry per project**, never one shared entry.

## What a healthy entry looks like

**Default (one stdio process per project)**, written by `codevira setup`:

```json
"codevira-my-project": {
  "$typeName": "exa.cascade_plugins_pb.CascadePluginCommandTemplate",
  "command": "/path/to/codevira",
  "args": ["--project-dir", "/abs/path/to/my-project"],
  "env": {"CODEVIRA_IDE": "antigravity"}
}
```

The key is `codevira-` plus the lower-cased folder name with anything outside
`a-z0-9-` turned into `-`. If `codevira` was not found on PATH at setup time,
`command` is the Python interpreter and `args` start with
`["-m", "mcp_server", "--project-dir", ...]`.

**Shared daemon (opt-in, 4.3.0)**, written by `codevira setup --daemon` (or by
`init`/`setup` once `codevira daemon install` has been run):

```json
"codevira-my-project": {
  "serverUrl": "http://127.0.0.1:7117/mcp",
  "headers": {
    "Authorization": "Bearer <token from ~/.codevira/daemon/token>",
    "X-Codevira-Project": "/abs/path/to/my-project"
  }
}
```

The port is 7117 unless you started the daemon on another one. In this form the
`X-Codevira-Project` header is what binds the project; there is no
`--project-dir`. A daemon entry carries the token, so the file is written 0600.
Switch back with `codevira setup --no-daemon`; both commands back every file up
first, under `~/.codevira/backups/client-configs/` (or `$CODEVIRA_HOME/backups/...`).

`setup` also writes a PreToolUse hook into `<project>/.agents/hooks.json` so a
`do_not_revert` decision can hard-block an edit in Antigravity.

## Symptom: `/ is a system directory` / `initialize: EOF`

```
codevira: Error: / is a system directory, not a project. The MCP server
cannot start with this project root. ... : calling "initialize": EOF
```

**Cause.** Only a stale *bare* `"codevira"` entry (no `--project-dir`) left by
codevira 3.7.0 can still do this. Antigravity spawns it with working directory
`/`, which codevira refuses as a project.

**Since 3.7.1** codevira no longer exits on that: it starts in *limited mode*
(the MCP handshake succeeds, memory tools answer with an "open a project" hint)
and `setup`/`init` no longer write a bare entry for Antigravity. If you still see
the EOF error, you are running a pre-3.7.1 server (restart Antigravity after
`pipx upgrade codevira`), or the bare entry is still in the config and the hint
is what you are seeing.

**Fix.**

1. Open the config file(s) above.
2. Delete the bare `"codevira"` entry (`args` is `[]` with no `--project-dir`,
   and it is not an HTTP `serverUrl` entry). Keep every `"codevira-<project>"`
   entry that points at a folder that still exists.
3. Delete `codevira-*` entries pointing at folders that no longer exist
   (e.g. old `/tmp/...` test dirs): they fail to launch. For a whole project,
   `codevira untrack /path/to/project` removes its entries from every detected
   IDE config surface (including both Antigravity files) and its data dir under
   `~/.codevira/projects/`; run it with `--dry-run` first.
4. Re-register the project: `cd /path/to/project && codevira init` (or `codevira setup`).
5. Restart Antigravity.

Memory is not lost by any of this: it lives in the project's `.codevira/`.

**Reusable cleanup.** If you prefer a script, this strips stdio entries that have
no `--project-dir` or whose folder is gone, backing up first. It deliberately
leaves daemon (`serverUrl`) entries alone:

```python
# save as fix-codevira-antigravity.py, run: python3 fix-codevira-antigravity.py
import json, os, time, shutil
FILES = [os.path.expanduser("~/.gemini/config/mcp_config.json"),
         os.path.expanduser("~/.gemini/antigravity/mcp_config.json")]
ts = time.strftime("%Y%m%d-%H%M%S")
for p in FILES:
    if not os.path.exists(p): continue
    d = json.load(open(p)); servers = d.get("mcpServers", {})
    drop = [n for n, c in servers.items()
            if n.lower().startswith("codevira") and "serverUrl" not in c
            and ("--project-dir" not in c.get("args", [])
                 or not os.path.isdir(c["args"][c["args"].index("--project-dir")+1]))]
    if not drop: print(f"· {p}: clean"); continue
    shutil.copy2(p, f"{p}.bak-{ts}")
    for n in drop: del servers[n]
    json.dump(d, open(p, "w"), indent=2); open(p, "a").write("\n")
    print(f"✓ {p}: removed {len(drop)} — {', '.join(drop)}")
print("Restart Antigravity to reload.")
```

`codevira doctor` reports related problems (`ghost_projects`,
`mcp_running_versions`, `claude_binding_conflict`).

---

## Historical — torch dlopen sandbox issue (resolved in v2.2.0)

**Status: no longer applicable.**

This page documented a macOS hardened-runtime sandbox failure where Google
Antigravity could not `dlopen()` PyPI's unsigned `torch` dylibs, which
degraded Codevira's semantic search to keyword-only and (in the worst case)
failed the `tools/list` step entirely.

**v2.2.0 removed semantic search entirely** — there is no ChromaDB, no
sentence-transformers, and no `torch`, so Codevira ships **no native ML
dylibs**. Decision search is pure SQLite FTS5 (keyword + BM25). The dlopen
failure described here can no longer occur, and Codevira works fully in
Antigravity like any other MCP client — no workaround needed.

If you hit a *different* native-library load error in Antigravity (for
example a tree-sitter grammar), please open an issue with the full
`tools/list` error output.

_The original analysis is preserved in the v2.1.2 / v2.2.0 CHANGELOG entries
and [Issue #10](https://github.com/sachinshelke/codevira/issues/10)._
