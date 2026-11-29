# Codevira vs other AI memory tools

A short, honest comparison for someone choosing a memory tool. Everything said
about codevira is checked against the code in this repository (version 4.3.0).
Statements about other tools are deliberately limited to what their own
projects say they are (see Sources) and may be out of date: we have not
re-tested them, we publish no benchmark numbers for them, and you should read
their docs before deciding.

## TL;DR

**Pick codevira if you**: code with AI agents, switch between tools (Claude Code, Cursor, Antigravity, Codex) on the same project, want locked decisions that block edits which undo them, and want everything local with no account.

**Look elsewhere if you**: need memory that is not about code, need a managed cloud service, or need memory shared live across machines (see "When NOT to use codevira").

## What codevira is

| Property | Codevira 4.3.0 |
|---|---|
| Scope | Per project. Each project has its own decisions, roadmap, sessions and code graph. |
| Tools served | Any MCP client. `codevira setup` writes MCP entries for the tools it detects (Claude Code, Claude Desktop, Cursor, Antigravity; `--ide` lists the choices) and, with the shared daemon, Codex. It also writes nudge files (`AGENTS.md`, `GEMINI.md`, `.github/copilot-instructions.md`, `.cursor/rules/codevira.mdc`). |
| Storage | Local files: JSONL and YAML under `<project>/.codevira/`, SQLite caches. Per-machine by default; `codevira init --shared` commits them for a team. |
| Network | None except an optional PyPI version check (`mcp_server/egress.py`, host allowlist `pypi.org`). `CODEVIRA_NO_NETWORK=1` turns it off. |
| License | MIT; no account, API key or signup. |
| MCP tools | 36 |
| Benchmarks | None published. Codevira is not benchmarked on conversational-memory suites such as LongMemEval. |

## What codevira is built around

### 1. One project memory shared by every AI tool

You decide something in Claude Code, then ask the same question in Cursor on the
same project: both read the same decision log. Project B has separate memory.
By default each AI tool session runs its own stdio server for its project (the project
is pinned in the entry, never guessed); the opt-in shared daemon
(`codevira daemon install`, `codevira setup --daemon`) serves every agent and
project from one local process.

### 2. Decision protection (`do_not_revert`)

Mark a decision as locked and the Decision Lock policy checks edits (Claude Code
hook) and commits (the git pre-commit hook from `codevira engine install-git-hook`)
against it. `--no-verify` on a commit overrides a single commit. Locked-decision
checks can also run over a commit range in CI.

### 3. Seven policies on one engine

| Trigger | Policy |
|---|---|
| Before an edit | Decision Lock, Anti-Regression (blocks re-introducing a bug recorded as fixed), Blast-Radius Veto |
| User submits a prompt | Relevance Inject (adds at most 3 relevant past decisions to the prompt) |
| After an edit | Post-Edit Graph Refresh |
| Stop | Token Budget (logged), Session-Log Enforcer (refuses the stop if commits shipped without a `write_session_log`) |

Hooks are installed for Claude Code; other editors get the decision checks
through the git hook.

### 4. Small, summary-first tool replies

Tools return summaries by default and full data with `full=true`.
`get_session_context()` returns a short brief (current focus, recent decisions,
top open items).

### 5. Local-first

No cloud account, and no data leaves the machine apart from the PyPI version
check above. Install: `pipx install codevira`, then `codevira setup`.

## What other tools may do better

- Managed cloud services (for example Mem0, Zep) exist if you want zero local setup or non-coding memory. Check their docs.
- Tools that publish conversational-memory benchmark scores (for example MemPalace, on its project page) may suit you if that is your metric; codevira publishes none.
- A tool built for one editor may integrate more deeply with that editor than a cross-tool layer can.

## When NOT to use codevira

- You need live memory shared across machines. Codevira has no sync service. You can move a setup with `codevira export setup` and `codevira import`, or share one decision log through git with `codevira init --shared`.
- You are not coding. The tools (graph, decisions, blast radius) are coding-specific.
- You want a managed service. Codevira is local-first software, not SaaS.
- You use one AI tool forever. The cross-tool layer is the point; with one tool a tool-specific memory may be simpler.

## Maturity

Codevira is a young project with a small community. If you hit a bug, file it on GitHub.

## Sources

- [Memory tool comparison: Mem0 vs Zep vs LangMem vs MemoClaw](https://dev.to/anajuliabit/mem0-vs-zep-vs-langmem-vs-memoclaw-ai-agent-memory-comparison-2026-1l1k)
- [Source-code comparison: Väinämöinen vs MemPalace vs claude-mem](https://dev.to/vainamoinen/vainamoinen-vs-mempalace-vs-claude-mem-a-source-code-level-comparison-of-ai-agent-memory-systems-4bk4)
- [claude-mem](https://github.com/thedotmack/claude-mem)
- [Mem0](https://mem0.ai)
- [Zep](https://www.getzep.com)
- [AGENTS.md spec](https://agents.md/)
