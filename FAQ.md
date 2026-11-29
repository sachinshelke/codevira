# Frequently Asked Questions

---

## Big Picture

### What is Codevira in one line?

A persistent memory layer for AI coding agents — so Claude Code, Cursor, Antigravity (and Codex) all share the same project context, decisions, and history on your local machine.

### Who is this for?

**Solo developers** working on local projects with AI coding tools. If you switch between AI agents (Claude Code in the morning, Cursor for autocomplete, Antigravity to test), Codevira makes them all share one memory of your project.

**Local-first, and team-safe when you opt in.** The decision log lives in `<project>/.codevira/` as plain JSONL. By default it is **per-machine** (`codevira init` adds `.codevira/` to `.gitignore`); `codevira init --shared` keeps it committed so teammates on the same repo share one log. Two engineers can then share one repo without silently losing decisions on merge: `codevira init` installs a deterministic git merge driver for the decision log, and `codevira repair-ids` fixes an already-merged store. The cross-project `global.db`, the code graph and other rebuildable caches sit under `~/.codevira/`.

### I'm on v1.x — should I upgrade to 2.0?

Probably yes, but read [MIGRATING.md](MIGRATING.md) first. Three default
behaviors changed (`init` indexes more, `agents` renders fewer files, and the
old `register` command was removed — use `setup`, or `init`, which since
v3.7.0 registers one user-scope server), all opt-out-able if you want the
legacy behavior. No data loss; existing `~/.codevira/global.db` migrates
safely. The upgrade is `pipx install --upgrade codevira`.

The biggest reason to upgrade: 2.0 introduces the **active guardian
engine** — codevira now intercepts every AI tool call and can block /
warn / inject context (7 engine policies today). Pre-2.0 was passive: the AI
looked things up only when it remembered to. Post-2.0 is active: codevira
surfaces relevant prior decisions, blocks reverts of `do_not_revert`
items, etc.

If you don't want the active layer (just the memory tools), you can
disable the engine with `CODEVIRA_ENGINE=0` in your shell — the rest
of codevira works identically to v1.x.

### What problems does Codevira actually solve?

1. **No more re-explaining your project every session** — `get_session_context()` brings any AI agent up to speed in one call
2. **Decisions stick** — `do_not_revert` flags + searchable decision log mean today's AI doesn't undo last week's careful work
3. **Cross-tool continuity** — switch between Claude Code, Cursor, Antigravity; project state carries over
4. **Lower token cost** — summary-first tool design means agents query for what they need, not "give me everything"

### Does Codevira send my code anywhere?

No. Everything runs locally. The context graph is a SQLite database under `~/.codevira/projects/<key>/graph/`, and decisions live in `<repo>/.codevira/decisions.jsonl`. Decision search is pure keyword/BM25 (FTS5) — no embeddings, no model download. Session logs, decisions, skills — all local. The only outbound connection codevira can make is an advisory version check against `pypi.org` that sends none of your code or decisions (`mcp_server/egress.py`); turn it off with `CODEVIRA_NO_NETWORK=1`. See [SECURITY.md](SECURITY.md).

---

## Setup

### How do I install Codevira?

```bash
# Recommended: global install via pipx
pipx install codevira

# Alternative: pip
pip install codevira
```

The full toolkit installs out of the box — no ML stack, no embedding model, no download on first use. Codevira ships with no vectors and no machine-learning dependencies, so the install stays small and there's no model to load.

Then, once, in each project you want tracked:

```bash
cd your-project
codevira init       # opt-in for this project; writes .codevira/, AGENTS.md and the MCP entries
```

(`codevira setup` configures every detected AI tool in one pass.)

### Do I need to run `codevira init` for every project?

You register the MCP server **once**, not per project. Since v3.7.0 `codevira init` (and `codevira setup`) writes a single **user-scope** server that resolves the active project from your editor's workspace at runtime — so N projects don't create N codevira entries in your IDE.

But you **do** run `codevira init` once in each repo you want tracked. As of v3.7.0 that's the explicit opt-in: codevira tracks **only** projects you've `init`-ed. A project you merely open in your editor stays **inert** — its tools return a "run `codevira init`" hint and nothing is written — so `~/.codevira/projects/` never fills with projects you never chose. `init` scaffolds that project's `.codevira/` and detects its languages. Want a per-project MCP entry for every tool (e.g. an IDE that can't advertise workspace roots)? Run `codevira init --per-project`. Want the old track-everything behavior? Set `CODEVIRA_AUTO_ADOPT=1`.

### Do I need to run the indexer every time?

No. Run `codevira init` once when you first set up a project. After that:
- The **live file watcher** auto-reindexes on every save (starts with the MCP server)
- The **git post-commit hook** (auto-installed by init) reindexes on every commit
- You can manually run `codevira index` or `codevira index --full` if needed

### Does codevira use embeddings or semantic search?

No — not in the default install, and that's deliberate. Decision search is pure keyword/BM25 ranking via SQLite FTS5 (`search_decisions(query)`). There are no vectors, no `sentence-transformers`, no ChromaDB, and nothing to download on first use. That keeps the install small and startup quick (no model to load).

An opt-in, off-by-default `[semantic]` path is listed as deferred in the roadmap for users who want vector recall on top of keyword search, but it does not ship in the default install — everything above works with zero ML dependencies.

### Does this work with non-Python projects?

Yes — with an honest split between two axes:

- **Full code intelligence** (code graph, blast radius, call graph via `get_node`, `get_impact`, `query_graph`): Python (stdlib `ast`) plus TypeScript, TSX, JavaScript, JSX, Go, and Rust (bundled tree-sitter grammars).
- **Language-agnostic memory** (decision capture + search, cross-IDE `AGENTS.md`, roadmap, sessions, skills): works for **any** language. For a language outside the code-graph set, the graph/symbol tools don't apply — the AI just `Read`s the file directly — but all of codevira's decision memory and enforcement still work.

So a Java, Ruby, or C# project gets the full cross-IDE decision memory and enforcement; it just doesn't get the tree-sitter code graph. `codevira init` auto-detects the language from project markers (`Cargo.toml`, `go.mod`, `tsconfig.json`, `pyproject.toml`, `package.json`, etc.) for the memory layer regardless.

### Can I use Codevira on a monorepo?

Yes. `codevira init` scans your project tree and automatically detects all directories containing source files. For a typical monorepo:

```
detected: apps, packages, libs, scripts
```

If you want to override, use CLI flags:
```bash
codevira init --dirs "services/api,services/worker,shared/lib"
```

Or edit `.codevira/config.yaml` after init.

### Do I need a GitHub account or any external service?

No. Codevira runs entirely locally. The context graph is a SQLite database, session logs and decisions are local files, and decision search is keyword-only (FTS5 — no external service, no model). The only network call is the optional PyPI version check (see above).

Outside your project, codevira keeps its own data under `~/.codevira/`: `global.db` (the registry of projects it tracks), per-project code graphs, logs and backups.

### How does cross-project memory work?

Each project's memory (decisions, roadmap, sessions, skills) is separate. What is shared across projects is the registry in `~/.codevira/global.db` (which projects exist on this machine; `codevira projects` lists them). Earlier versions also synced learned preferences and rules between projects; those features were removed in 3.0.0 and 4.0. Memory from one project is not shown in another.

### How do I back up Codevira's memory or move it to a new machine?

From v3.3.0 there's a one-command path:

```bash
# old machine — bundles .codevira/ + your global learning into one tar.gz
codevira export setup

# new machine — restores the project memory and merges global learning
codevira import codevira-setup-<timestamp>.tar.gz
codevira init   # re-register IDE hooks, rebuild the index
```

`import` refuses to overwrite an existing non-empty `.codevira/` unless you pass `--force` (which backs it up to `.codevira.pre-import-<ts>/` first). Don't commit the archive — it may contain learning from your other projects.

If you prefer the manual route (or are on < 3.3.0), Codevira's state splits into three tiers, and only one of them needs deliberate care:

**1. `.codevira/` — the canonical project memory** (decisions, sessions, outcomes, skills, roadmap, archived working memory, config). By default this is per-machine: `codevira init` adds `.codevira/` to `.gitignore`. If you ran `codevira init --shared`, it is committed and `git clone` on the new machine carries the memory automatically.

Otherwise git won't carry it. Copy the `.codevira/` directory across — the JSONL files in it ARE the canonical store, so a plain directory copy (or tarball) is a complete backup:

```bash
tar -czf codevira-backup.tar.gz .codevira/
```

> Note: on codevira **< 3.3.0**, `codevira export decisions` dumped only the legacy pre-v3 SQLite store and exported 0 rows on v3.x projects. From 3.3.0 it reads the canonical JSONL store (with per-table legacy fallback), so either the directory copy or `codevira export` works.

**2. `.codevira-cache/` — per-machine, rebuildable.** Live working memory, activity heatmap, FTS index. Don't copy it. If you have uncommitted working-memory entries you want to keep, archive them into the canonical store first:

```bash
codevira working commit <session_id>
```

**3. `~/.codevira/` — global state.** `global.db` (project registry), code graphs, logs, backups. Not part of the project memory; it rebuilds as you run `codevira init` and use codevira on each project, so you normally don't copy it.

On the new machine: install Codevira, run `codevira init` (or the setup wizard) in each project to re-register the MCP server and IDE hooks, and pull/copy the memory as above. The SQLite graph index rebuilds from source — it doesn't need to be copied.

---

## Usage

### How does cross-tool continuity actually work?

You start a session in Claude Code: "build the auth flow." You make decisions, write code, the AI calls `write_session_log()` at the end. Now you switch to Cursor for some autocomplete work — Cursor's AI calls `get_session_context()` and instantly sees:

- Current phase: "Auth flow implementation"
- Next action: "wire refresh-token rotation into `src/auth.py`"
- Recent decisions: "Using JWT with 24h expiry (not session cookies — see decision log)"
- Working memory (recent scratchpad): "verified the login handler rejects expired tokens"
- Files touched recently: `src/auth.py`, `tests/test_auth.py`
- Style: keep answers short, tests first

No need to re-explain. Switch to Antigravity to run tests — same memory. The AI tools are interchangeable; the project state is persistent.

### Which transport should I use — stdio or HTTP?

**Two supported setups; both handle every project.**

| Setup | What runs | Use it when |
|--------|-----|-----|
| **Per-session stdio** (default) | each AI tool session starts its own `codevira` for its project | one or two tools and projects open at a time |
| **Shared daemon** (4.3.0, optional) | one local process for every agent, project and worktree | many agents, worktrees or projects at once: indexing and file watching happen once, not per session |

**Switching to the shared daemon:**

```bash
codevira daemon install                 # macOS: start at login, restart on crash
codevira setup --daemon --all-projects  # point every registered project's AI tools at it
```

The daemon listens on 127.0.0.1 only, refuses any Host or Origin that is not localhost, and needs the token in `~/.codevira/daemon/token` (see [SECURITY.md](SECURITY.md)). Each AI
tool's entry names its project (`X-Codevira-Project` header, written for you), and every call
carries it, so memory lands in the right project; a call that names none is refused and writes
nothing. Claude Code, Cursor, Antigravity and Codex talk to it over HTTP; Claude Desktop, which
only runs commands, goes through `codevira connect --project <path>`. Worktrees use their main
project's entry. `codevira setup --no-daemon` restores a project's previous config exactly.

**`codevira serve`** is the older single-project HTTP/HTTPS preview server (one project per process, default port 7007); the
shared daemon is the way to serve several projects from one process.

### How do I configure Claude Desktop specifically?

Claude Desktop requires the `command`+`args` format in its own config file — the `url` format is not supported.

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`:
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

Find the full binary path with: `which codevira`

### How do I use the HTTP transport with Claude Code?

Start the server in a terminal:
```bash
codevira serve --https --port 7443 --project-dir /path/to/your-project
```

Register the URL as an HTTP MCP server in Claude Code (for example `claude mcp add --transport http codevira https://localhost:7443/mcp`), or put this in an MCP config file your client reads:
```json
{
  "mcpServers": {
    "codevira": {
      "url": "https://localhost:7443/mcp"
    }
  }
}
```

Node.js (used by Claude Code) requires a trusted HTTPS certificate. To set that up once:
```bash
brew install mkcert && mkcert -install
launchctl setenv NODE_EXTRA_CA_CERTS "$(mkcert -CAROOT)/rootCA.pem"
echo 'export NODE_EXTRA_CA_CERTS="$(mkcert -CAROOT)/rootCA.pem"' >> ~/.zshrc
```

Then restart Claude Code. Certs are auto-generated at `~/.codevira/certs/` on first `serve --https`.

### My agent isn't calling the MCP tools — why?

Common causes:

1. **MCP config not written** — run `codevira init` in your project; it auto-injects config into the AI tools it detects (Claude Code, Claude Desktop, Cursor, Antigravity)
2. **IDE needs restart** — most AI tools require a restart to pick up new MCP servers
3. **Binary not in PATH** — check that `codevira` is accessible; if installed via pipx, verify `~/.local/bin` is in your PATH
4. **Wrong project directory** — the config's `cwd` (stdio) or `--project-dir` (HTTP) must point to the project where `.codevira/config.yaml` exists
5. **Claude Desktop config format** — Claude Desktop uses `command`+`args`, not `url`. The `url` format only works in Claude Code CLI

Test manually: run `codevira` from your project directory — it should start without errors.

### What happens if I skip PROTOCOL.md?

Your agent will still work — the MCP tools are always available. But without following the session protocol, agents won't orient to the current phase, won't check blast radius before changes, and won't write session logs. The protocol is what makes memory accumulate across sessions.

### Can multiple developers share the same graph?

The context graph lives in `~/.codevira/projects/<key>/graph/graph.db` (SQLite), outside the repo: it holds local index data and rebuilds from source. The canonical, team-shareable memory is the JSONL in `.codevira/` (decisions, sessions, skills) — run `codevira init --shared` to keep it committed and share it across the team; the graph index stays local and per-machine.

**v3.7.0 makes this safe for real cross-engineer work.** Before, two engineers on two branches could both mint the same decision id; `git merge` combined the appended lines cleanly and one decision was silently shadowed on read. Now `codevira init` installs a **git merge driver** that resolves those collisions deterministically (both sides converge), `read_merged` warns if a collision slips through, and `codevira repair-ids [--apply]` fixes an already-merged store. Commit `.gitattributes` so teammates inherit the driver mapping (each still runs `codevira init` once to configure it locally; `codevira doctor` flags the gap otherwise).

### Can I use Codevira without a roadmap?

Yes. If the roadmap doesn't exist, `get_roadmap()` auto-creates a minimal Phase 1 stub on first call. You can use all graph, search, decision, and code-reader features without ever touching the roadmap.

### Why is my agent reading the roadmap from a different project?

Codevira never guesses the project. Claude Code, Claude Desktop and Antigravity get a per-project entry that pins `--project-dir`; Cursor gets one shared entry that binds from the editor's workspace roots. If a Cursor-style shared entry shows the wrong project, your client isn't advertising workspace roots. Two fixes:

- **Pin explicitly** — set `CODEVIRA_PROJECT_DIR=/path/to/project` in that server's `env` (or run with `--project-dir`), which overrides roots resolution.
- **Per-project entries** — run `codevira init --per-project` (or `CODEVIRA_INIT_PER_PROJECT=1`) to register a distinct server per project instead of the shared one.

Run `codevira doctor` — the `project_binding` check shows exactly which project the server resolved to and why.

### What is the function-level call graph?

Codevira tracks which functions call which — not just file-level imports. Use:
- `query_graph(file, symbol, "callers")` — who calls this function?
- `query_graph(file, symbol, "callees")` — what does this function call?
- `get_impact(file_path)` — blast radius: who depends on this code before you change it

---

## Architecture

### What's the difference between the graph and the decision store?

| | Context Graph | Decision Store |
|---|---|---|
| **Storage** | SQLite (`graph.db` under `~/.codevira/projects/<key>/graph/`), per-machine, rebuilds from source | JSONL (`.codevira/decisions.jsonl`), per-machine by default, git-tracked with `init --shared` |
| **Content** | File metadata, dependencies, symbols, call edges | Decisions, fix history, rationale |
| **Used by** | `get_node`, `get_impact`, `query_graph` | `search_decisions`, `record_decision` |
| **Search** | Graph traversal (callers/callees, blast radius) | Keyword/BM25 (FTS5) — no vectors, no model |
| **Best for** | "What does this file do? Who calls this function?" | "What did we decide about X, and why?" |

### Does Codevira send my code anywhere?

No. Everything runs locally (the one exception is the optional PyPI version check described above, which carries none of your data):
- Context graph is a local SQLite database (rebuilds from source)
- Decisions live in `.codevira/decisions.jsonl` and are searched with FTS5 keyword/BM25 — no embeddings, no model
- Session logs and skills are local files
- Global memory (`~/.codevira/global.db`) is a local file
- The MCP server runs as a local subprocess

Your code never leaves your machine.

### How does decision search work — does it need a model?

No model, no download. `search_decisions(query)` ranks the decision log with SQLite FTS5 (keyword + BM25), so it's instant, deterministic, and adds zero ML dependencies. An opt-in `[semantic]` vector path is deferred (see ROADMAP.md), but the default install is keyword-only by design.

---

## Troubleshooting

### The MCP server crashes on startup

```bash
# Verify the binary works
codevira --help

# Test server startup from your project dir
cd your-project
codevira
```

Common causes: wrong Python version (requires 3.10+), missing `mcp` package, or the project was never initialised (run `codevira init` first; an uninitialised project's tools answer with a "run `codevira init`" hint). `codevira doctor` diagnoses most of these.

### Database corruption

If the SQLite graph database is corrupted, rebuild it from source:
```bash
codevira index --full
```
If the file cannot even be opened, delete `~/.codevira/projects/<key>/graph/graph.db` (`<key>` is the folder named after your project path; `codevira projects` lists tracked projects) and run `codevira index --full` again. Do not touch `.codevira/`: that is your memory.

The decision store (`.codevira/decisions.jsonl`) is plain JSONL — it's never an index to rebuild; the FTS5 search index over it lives in the rebuildable cache.

### The index is out of date

```bash
# Rebuild from scratch
codevira index --full

# Or re-index just stale files
codevira index
```

The live file watcher and git post-commit hook normally keep this current, so you rarely need to run it by hand.

### `get_node()` returns `index_status.stale: true`

The file has been modified since the last index build. The graph node is still valid, but symbol/call-edge details may be outdated. Run `codevira index` (or just save the file again — the watcher reindexes on save) to refresh it.

---

## Contributing & Issues

### How do I report a bug?

Open a [bug report](https://github.com/sachinshelke/codevira/issues/new?template=bug_report.md) on GitHub. Include your OS, Python version, AI tool, and the full error message.

### How do I request a feature?

Open a [feature request](https://github.com/sachinshelke/codevira/issues/new?template=feature_request.md). Describe the problem you're trying to solve.

### I found a security vulnerability

Please **do not** open a public issue. Email **sachin@prayog.io** directly. See [SECURITY.md](SECURITY.md).

### How do I contribute code?

Read [CONTRIBUTING.md](CONTRIBUTING.md) — covers forking, branching, PR process, and AI-assisted contribution workflows.
