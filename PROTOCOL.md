# Agent Session Protocol

Every AI coding agent working on this project MUST follow this protocol.
This applies to Claude Code, Cursor, and any other AI tool.

---

## WHY THIS EXISTS

Without this protocol, every session starts blind and an agent re-discovers what is
already known (past decisions, open work, which files are risky to change).
With it, a few small tool calls hand the agent that context up front.

---

## SESSION START (mandatory, every session)

### Step 1 — Catch up on project state
```
get_session_context()
```
The ~500-token "catch me up" orientation call. Returns current focus, recent decisions, top open items, and working-memory scratchpad. Call this FIRST — without it you're blind to the project's history.

### Step 2 — Orient to the roadmap
```
get_roadmap()
```
Read: current phase, next_action.
Confirm the task aligns with the current phase. If not, flag it.

### Step 3 — Check institutional memory (for non-trivial tasks)
```
search_decisions(query)
```
FTS5 keyword search of past decisions before making a choice. Prevents re-litigating settled issues.

### Step 4 — Classify the task
Determine task type:
- `small_fix` — 1 file, low impact
- `medium_change` — 2-4 files
- `large_change` — 5+ files or phase-level
- `research` — no code changes

### Step 5 — Load context for relevant files
```
get_node(file_path)      # for each file you will touch
get_impact(file_path)    # for each file you will MODIFY
```
Read rules and `do_not_revert` flags BEFORE writing a line.

### Step 6 — Find patterns
```
query_graph(file_path, "symbols")                  # symbols the file defines
query_graph(file_path, symbol, "callers")          # who already uses this?
```
Then Read the file (or the relevant part of it) yourself. Find existing implementations. Never rewrite what exists.

### Step 7 — Ensure the roadmap phase is current (if multi-file)
```
get_phase(phase_number)                       # read the phase you're working in
update_phase_status(status)                   # mark it in_progress if not already
```
Multi-file work is tracked via roadmap phases + working memory, not a separate changeset. If your change is a phase of work, make sure that phase reflects reality before you start.

---

## DURING THE SESSION

### CODE READING HIERARCHY

Read the least that answers the question. Use in order:

| Step | Tool | Returns |
|---|---|---|
| 1 | `get_node(file_path)` | Role, layer, stability, `do_not_revert` flag, rule and connection counts (`full=true` for the lists) |
| 2 | `query_graph(file_path, symbol, query_type)` | Callers, callees, tests, dependents or symbols of a file or function |
| 3 | Read the file (only the lines you need) | The code itself |

`get_signature` and `get_code` were removed in 4.0 (they measured zero calls); read the file directly instead.

Read the whole file when:
- The file is a config, YAML, SQL, Markdown, or other non-code file
- You need broad structural understanding of a file with no graph node
- The graph shows many symbols you all need to understand together

### Function-level intelligence
```
query_graph(file_path, symbol, "callers")    # who calls this function?
query_graph(file_path, symbol, "callees")    # what does it call?
query_graph(file_path, symbol, "tests")      # what tests cover it?
query_graph(file_path, None, "dependents")   # who depends on this file?
```

### During coding
- Invoke Reviewer if the file has `stability: high` or `do_not_revert: true`
- Run tests after each file change
- If blast radius grows beyond expected -> re-check with `get_impact()`

---

## SESSION END (mandatory, every session)

### Step 1 — Update roadmap
```
update_next_action("Exact description of what needs to happen next")
```

### Step 2 — Close or advance the phase
```
# If you finished a phase:
complete_phase(phase_number, key_decisions=["key decision 1", "key decision 2"])

# If ending mid-phase (session limit or blocker):
update_phase_status(status="in_progress")    # or "blocked", with the reason
```

### Step 3 — Write session log
```
write_session_log(
  session_id="<8-char slug>",
  task="<developer's original prompt>",
  phase="<current phase number>",
  files_changed=["src/services/generator.py"],
  decisions=[
    {"file_path": "src/service.py", "decision": "Used retry pattern", "context": "API calls timeout"}
  ],
  next_steps=["Write integration tests", "Update docs"]
)
```

---

## MULTI-FILE FIX RULES

1. If the work is a phase, ensure its roadmap phase is current before you start (`get_phase` / `update_phase_status`)
2. NEVER end a session with a phase left `in_progress` without documenting the blocker via `update_phase_status`
3. If picking up an existing phase: read it with `get_phase` to see what's pending

---

## RULES THAT ARE NEVER NEGOTIABLE

| Rule | Source |
|---|---|
| `do_not_revert: true` files require explicit justification to change | graph nodes |
| `stability: high` files require Reviewer approval before merge | graph nodes |
| Session log must be written at session end | protocol |

---

## MCP SERVER SETUP

The MCP server must be running for this protocol to work.

**Quick setup (recommended):**
```bash
pip install codevira    # or: pipx install codevira
cd your-project
codevira init               # auto-detects everything, auto-injects IDE configs
```

Restart your AI tool after init. Verify: ask your agent to call `get_roadmap()`.

**Manual config (if auto-inject didn't work):**

Codevira supports two MCP transports:
- **stdio (default + recommended)** — as of v3.7.0, ONE user-scope `codevira`
  server (no `--project-dir`, no `cwd`) that resolves the active project from
  the MCP client's workspace roots at runtime. One registration covers every
  project.
- **Shared daemon (opt-in, 4.3.0)** — one local process for every agent and project.
  `codevira daemon install`, then `codevira setup --daemon`; undo with
  `codevira setup --no-daemon`. See the README.
- **HTTP/HTTPS (preview)** — `codevira serve`, single-project only. Use stdio or the daemon for multi-project work.

**Claude Code CLI, Cursor** — stdio, single user-scope entry (resolves the project from workspace roots):
```json
{
  "mcpServers": {
    "codevira": {
      "command": "codevira",
      "args": []
    }
  }
}
```
To PIN a specific project instead of resolving from roots (the `--per-project`
shape), add `"args": ["--project-dir", "/path/to/your-project"]` or
`"cwd": "/path/to/your-project"`.

**Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`) — can't advertise roots, so it uses an explicit pin:
```json
{
  "mcpServers": {
    "codevira": {
      "command": "/path/to/codevira",
      "args": ["--project-dir", "/path/to/your-project"]
    }
  }
}
```

**Claude Code CLI** — HTTP transport (start server first, then register URL):
```bash
codevira serve --https --port 7443 --project-dir /path/to/your-project
```
```json
{
  "mcpServers": {
    "codevira": {
      "url": "https://localhost:7443/mcp"
    }
  }
}
```

**Google Antigravity** (`~/.gemini/antigravity/mcp_config.json`):
```json
{
  "mcpServers": {
    "codevira": {
      "$typeName": "exa.cascade_plugins_pb.CascadePluginCommandTemplate",
      "command": "codevira",
      "args": []
    }
  }
}
```

---

## GRAPH REFRESH (after creating a new file)

The code graph updates itself: the running server reindexes changed files
incrementally. To force it, or to index a new file right away, run in a terminal:

```bash
codevira index          # incremental: only files that changed
codevira index --full   # rebuild from scratch
```

Existing enriched graph nodes are never overwritten by an incremental pass.
