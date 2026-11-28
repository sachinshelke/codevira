# Codevira — Architecture (4.3.0)

> Codevira is a cross-IDE decision-enforcement layer: a local MCP server plus
> lifecycle hooks, backed by plain files in your project. No cloud, no
> vector database. MIT.
>
> Release history is in [`CHANGELOG.md`](../CHANGELOG.md); this page describes
> the code as it is on the 4.3.0 branch. Where it names a version, that is
> where a behaviour changed, not a promise about older releases.

## The three layers (top to bottom)

```
┌───────────────────────────────────────────────────────────────────┐
│  YOUR AI TOOL                                                     │
│  Claude Code / Cursor / Antigravity / Claude Desktop / Codex      │
│  (MCP config written by `codevira setup`; other MCP clients can   │
│  be pointed at `codevira` by hand)                                │
└───────────────────────────────────────────────────────────────────┘
                            │
                            │  MCP: stdio JSON-RPC (default), or
                            │  Streamable HTTP via the shared daemon
                            ↓
┌───────────────────────────────────────────────────────────────────┐
│  CODEVIRA MCP SERVER   (mcp_server/server.py)                     │
│                                                                   │
│  36 tools (verify: `list_tools()` in mcp_server.server):          │
│    Decisions (11): record_decision / search_decisions /           │
│               list_decisions / list_tags / supersede_decision /   │
│               check_conflict / get_history / reaffirm_decision /  │
│               set_decision_flag / mark_decision_outdated /        │
│               expand (full records for summary-first results)     │
│    Sessions (2): write_session_log / get_session_context          │
│    Phases (8): get_roadmap / get_phase / add_phase /              │
│               update_phase_status / defer_phase / complete_phase  │
│               / bulk_import_phases / update_next_action           │
│    Code graph (4): get_node / get_impact / query_graph /          │
│               get_playbook                                        │
│    Working memory (4): working_add / working_get /                │
│               working_promote / get_working_context               │
│    Skills (6): record_skill / get_skill / apply_skill_outcome /   │
│               list_skills / supersede_skill /                     │
│               promote_skill_to_playbook                           │
│    Provenance (1): origin_of                                      │
│                                                                   │
│  Engine (mcp_server/engine/): 7 policies register by default      │
│    PreToolUse → DecisionLock blocks Edit/Write that violate a     │
│                 do_not_revert decision                            │
│                 + AntiRegression blocks reintroducing a fix       │
│                 + BlastRadiusVeto warns on high-impact edits      │
│    UserPromptSubmit → RelevanceInject adds <=3 relevant decisions │
│                       (or nothing when none score high enough)    │
│    PostToolUse → PostEditGraphRefresh keeps the code graph fresh  │
│    SessionStart/Stop → SessionLogEnforcer: refuses a Stop that    │
│                 shipped commits with no write_session_log (4.0+;  │
│                 CODEVIRA_SESSION_LOG_ENFORCER_MODE=warn|off)      │
│    Stop → TokenBudgetPersist writes the session's token summary   │
│           to <data dir>/logs/token_budget.jsonl (telemetry only)  │
│  The same evaluator also runs as a git pre-commit hook            │
│  (`codevira engine install-git-hook`), so locked decisions are    │
│  enforced from any editor.                                        │
└───────────────────────────────────────────────────────────────────┘
                            │
                            │  read/write — all writes go through
                            │  mcp_server.storage.atomic for crash-
                            │  safety + cross-process file locking
                            ↓
┌───────────────────────────────────────────────────────────────────┐
│  YOUR PROJECT FOLDER                                              │
│                                                                   │
│  .codevira/               ← source of truth for memory            │
│    decisions.jsonl       ← decision log (append-only, locked,     │
│                            line-atomic appends)                   │
│    outcomes.jsonl        ← git-observed kept/modified/reverted    │
│    sessions.jsonl        ← session logs                           │
│    skills.jsonl          ← skill library                          │
│    roadmap.yaml          ← phase tracking (since 4.3.0 always     │
│                            here, so it moves with the project)    │
│    enforcement.yaml      ← per-decision enforcement policy        │
│    config.yaml           ← project settings                       │
│    digest.jsonl, manifest.yaml  ← derived, regenerable            │
│                                                                   │
│  AGENTS.md                ← codevira-managed block, 5 KB cap,     │
│                             marker-bounded (your own content      │
│                             outside the markers is preserved)     │
│                                                                   │
│  .codevira-cache/        ← gitignored, rebuildable, per-machine   │
│    fts5.sqlite           ← FTS5/BM25 index (decisions, skills)    │
│    working.jsonl, activity.jsonl ← working memory / attention log │
│    active_sessions.jsonl, enforcer_outcomes.jsonl ← Stop-hook     │
│                            bookkeeping                            │
└───────────────────────────────────────────────────────────────────┘
┌───────────────────────────────────────────────────────────────────┐
│  YOUR MACHINE   (~/.codevira/, or $CODEVIRA_HOME)                 │
│    global.db             ← registry of projects on this machine   │
│    projects/<key>/graph/graph.db   ← code graph (tree-sitter)     │
│    projects/<key>/graph/fixes.db   ← git fix history              │
│    projects/<key>/worktrees/<wt-key>/graph/  ← worktree caches    │
│    daemon/token, logs/   ← shared-daemon token, crash/daemon logs │
└───────────────────────────────────────────────────────────────────┘
```

> **Is `.codevira/` committed?** Not by default. `codevira init` stops git
> from tracking existing memory files, and `codevira doctor`'s
> `committed_memory` check warns if they are tracked, because committed
> memory travels to every clone and copy of the repo. A team that wants one
> shared decision log runs `codevira init --shared` (sets `git_shared: true`;
> a merge driver reconciles concurrent appends). `digest.jsonl`,
> `manifest.yaml` and lock files are derived and always git-ignored;
> `AGENTS.md` stays committed because Codex and Copilot read it without
> running codevira.

> **Where is the code graph?** `<data dir>/graph/graph.db`, which for a
> normal install is `~/.codevira/projects/<key>/graph/graph.db` (a linked
> worktree gets its own directory under the main project's `worktrees/`;
> an older project that was never centralized can still resolve its data
> dir to the in-repo `.codevira/`). `.codevira-cache/graph.sqlite` and
> `hash-cache.db`, named in older versions of this page, are not written by
> the current code.

## Concurrent-write safety

Writes in the product surface are meant to go through the three helpers
in `mcp_server/storage/atomic.py` (a new write site that bypasses them is a
review red flag; a full audit of every call site was not re-run for 4.3.0):

| Helper | Use |
|---|---|
| `atomic_write_text(path, content, *, mode=None)` | Whole-file replacement (yaml, json, config). Writes to a unique tmp via `tempfile.mkstemp` in the same dir, `fsync` if supported, then `os.replace(tmp, path)` — atomic on Posix, near-atomic on Windows. |
| `atomic_write_bytes(path, content, *, mode=None)` | Same, for binary payloads. |
| `file_lock(path, *, exclusive=True)` (context manager) | Held around any read-modify-write of a shared file. Posix uses `fcntl.flock`; Windows uses a sentinel `.lock` file with a 5-second retry. Acquires the in-process `threading.Lock` first so two threads in the same process can't both pass through the OS-level lock (which on macOS is per-fd, not per-process). |

This contract was consolidated in the v3.0.0 RC hardening rounds
after the audit caught two distinct race shapes under 50-thread
stress: an *atomic-rename race* (fixed `.tmp` suffix racing on
`os.replace`) and a *lost-update race* (unlocked read-modify-write
on `manifest.yaml` and `roadmap.yaml`). Both are now provably-fixed
via regression tests in `tests/storage/test_concurrent_writes.py`
(in-process) and `tests/storage/test_cross_process_writes.py`
(20 subprocesses via `multiprocessing.spawn`).

The append-only paths (`decisions.jsonl`, `outcomes.jsonl`,
`sessions.jsonl`) get the same locking through
`jsonl_store.append` / `append_many`, which delegate to
`atomic.file_lock`. The append itself is line-atomic — concurrent
appenders never interleave bytes.

For an adversarial probe of the storage layer (process kill mid-lock,
corrupt files, symlink traversal, malformed MCP payloads, read-only
directories; 8 attack categories), see `scripts/chaos_smoke.py`. Run with:

```bash
.venv/bin/python scripts/chaos_smoke.py
```

It prints PASS/FAIL/SKIP per attack. It is not part of the release gates.

## One shared daemon (optional, new in 4.3.0)

By default each AI tool session spawns its own stdio server. `codevira daemon` is a single
long-running process (127.0.0.1 only, Bearer token in `~/.codevira/daemon/token`, Host and Origin
checked) that serves every session over MCP Streamable HTTP in stateless mode.

- **Project per request, never guessed.** The `X-Codevira-Project` header (or `?project=`) is put
  in a ContextVar before the MCP layer sees the request; `paths._resolve_project_root` reads it
  and raises `ProjectNotBoundError` when it is absent, so an unbound call writes nothing. There
  is no fallback to the daemon's own folder. (The July 2026 shared-server design failed because
  it guessed from cwd and last use; see D000128 and its supersession D00014J.)
- **Background work keeps its project.** Threads and timers started for a request run under
  `with_current_project`; the fan-out buffer, auto-init state, watcher circuit breaker and index
  lock are per project.
- **One slow call does not stall the rest.** Sync tool handlers run in `asyncio.to_thread`.
- **Watchers are per project and lazy**: started on first use, stopped after 15 idle minutes.
- **Lifecycle**: `daemon install` writes a launchd agent (`KeepAlive` on crash). The daemon
  re-executes itself, same pid, port and token, when the installed package changes on disk
  (`_code_identity`), and keeps `daemon.log` under 10 MB.
- **Clients**: `codevira setup --daemon` writes per-project HTTP entries for Claude Code, Cursor,
  Antigravity and Codex (header = project root; the token only in user-level files, 0600) and a
  `codevira connect --project <path>` stdio bridge entry for Claude Desktop, with a backup of
  every file and a `--no-daemon` revert that restores the original bytes when the file is
  unchanged since. Claude Code resolves a worktree session to the main checkout's entry, so
  worktrees need none. Once the daemon is set up, `init` and plain `setup` use it for new
  projects (`--no-daemon` opts out).

## Git worktrees

A linked worktree is not a project. Memory resolves to the main checkout
(`storage.paths._main_worktree_root`); `register_project` refuses worktree paths; the worktree's
rebuildable caches live under `~/.codevira/projects/<main-key>/worktrees/<worktree-key>/` and are
collected automatically (`worktree_registry.gc_worktree_caches`: gone from `git worktree list`,
or unused 30 days; locked worktrees kept). `CODEVIRA_WORKTREE_ISOLATED=1` restores per-worktree
projects.

## Source-of-truth vs cache

| Layer | Files | Lifetime |
|---|---|---|
| **Source of truth** | `.codevira/*.jsonl` + `roadmap.yaml`, `config.yaml`, `enforcement.yaml` | Permanent. Per-machine unless the repo opted into `init --shared` (see above). |
| **Derived** | `.codevira/digest.jsonl`, `manifest.yaml`; `AGENTS.md` block | Regenerated from `decisions.jsonl` by `codevira sync` or any write. |
| **Cache** | `.codevira-cache/` and `~/.codevira/projects/<key>/graph/` | Rebuildable. Gitignored / outside the repo. Per-machine. |

The cache and derived files are always rebuildable from the source of
truth: `codevira sync` regenerates the derived files and the FTS5 index, and
`codevira index` rebuilds the code graph. No one ever has to copy a binary
blob.

## Decision write path

```
record_decision("Use bcrypt", file_path="auth.py", do_not_revert=True,
                tags=["security", "auth"])
    │
    ↓
mcp_server/storage/decisions_store.py::record()
    │
    ├─ 1. paths.ensure_dirs()  (creates .codevira/ + .codevira-cache/)
    │
    ├─ 2. jsonl_store.append_with_generated_id(
    │       .codevira/decisions.jsonl,
    │       {"ts": "...", "decision": "...", "tags": [...], ...}
    │     )
    │     → returns "D000007"
    │
    ├─ 3. manifest.incremental_add(.codevira/manifest.yaml, record)
    │     → adds D000007 to tags["security"], tags["auth"], files["auth.py"]
    │
    ├─ 4. fts5_index.add_decision(.codevira-cache/fts5.sqlite, record)
    │     → inserts row for BM25 keyword search
    │
    └─ 5. agents_md_generator.sync_after_write()
          → regenerates the codevira block in AGENTS.md
          → preserves any user content outside the
            <!-- codevira:begin ... --> / <!-- codevira:end --> markers
          → keeps the block within its 5 KB cap
```

Same pattern for `supersede_decision`, `set_decision_flag`,
`reaffirm_decision`, and `mark_decision_outdated` (v3.7.0). The
append-only contract means amendments are appended as new lines that
reference the original by id; the read path merges them in order.

## Relevance-gated injection

When a user submits a prompt, the `UserPromptSubmit` hook fires:

```
mcp_server/engine/policies/relevance_inject.py::RelevanceInject.evaluate()
    │
    ├─ Gate 1: event type == USER_PROMPT_SUBMIT
    ├─ Gate 2: prompt length ≥ 10 chars
    ├─ Gate 3: config mode != "off"
    ├─ Gate 4: .codevira/ initialized
    │
    ├─ Load manifest.yaml + digest.jsonl (KB range, fast)
    │
    ├─ Extract candidates:
    │   - tag_candidates  = manifest.tags ∩ prompt words
    │   - file_candidates = manifest.files ∩ prompt substrings (full + basename)
    │   - fts_candidates  = FTS5 BM25 search(prompt, limit=12)
    │
    ├─ Score each candidate:
    │   tag_score   = 0.4 per matching tag
    │   file_score  = 0.4 per file match
    │   fts_score   = 0.2 × (0.5^rank)
    │   weight      = outcome confidence × recency (4.1+); a digest row
    │                 without a timestamp falls back to its stored weight
    │   total       = (tag + file + fts) × max(weight, 0.1)
    │
    ├─ Filter: drop decisions below min_score (0.10)
    ├─ Cap: top 3 by score (config.inject_max_decisions)
    │
    ├─ Render block (cache-stable: no timestamps or scores):
    │     <codevira-context cache_key="<16 hex chars of sha256>">
    │     Prior decisions you may want to consider:
    │
    │     🔒 **D000001** Use bcrypt for password hashing  `auth.py`
    │         ↳ <short "why", when the decision carries one>
    │     • **D000003** Always use context.Context as first arg  `main.go`
    │
    │     If your current request conflicts with any of these, surface
    │     the conflict to the user before proceeding.
    │     </codevira-context>
    │
    ├─ Enforce the 600-token budget (stop adding decisions once one
    │  would not fit)
    │
    └─ Return PolicyVerdict.inject(context=block, metadata={...})
        OR  PolicyVerdict.allow() (off-topic → 0 tokens)
```

The deterministic byte output (sorted IDs, no timestamps) makes the
injected block identical across identical inputs → Anthropic's prompt
cache hits on repeat prompts → free tokens on subsequent calls.

## Code graph and indexing

- **Parsing** (`indexer/`): Python uses stdlib `ast`; TypeScript, JavaScript,
  Go and Rust use tree-sitter grammars (`pyproject.toml` dependencies). Other
  languages are not parsed; agents Read those files directly.
- **Store**: SQLite `graph.db` (see "Where is the code graph?" above).
  `get_impact`, `query_graph` and `get_node` read it.
- **Incremental reindex (4.3.0)**: the file watcher re-parses only changed
  files and applies the result in one transaction; reindexes are serialized
  across processes by a file lock. Worktrees and nested checkouts are not
  indexed (`indexer/exclusions.py`).

## Other modules worth knowing

| Module | Role |
|---|---|
| `mcp_server/setup_wizard.py`, `ide_inject.py`, `register_all.py`, `setup_daemon.py` | `codevira setup` / `init`: detect AI tools and write their MCP config (stdio entries, or daemon entries with `--daemon`) |
| `mcp_server/engine/` | Policies, event model, and the Claude Code / Antigravity / git wiring |
| `mcp_server/doctor.py` | `codevira doctor` health checks |
| `mcp_server/memory_undo.py`, `cli_memory.py` | `codevira memory snapshot / list / undo` for `.codevira/` |
| `mcp_server/storage/` | Everything that touches `.codevira/`: decisions, skills, working memory, atomic writes, id repair |

## Sizing

Concrete sizes and start-up times depend on the machine and project and are
not tracked here. Two structural facts hold: there is no embedding model or
vector database (decision search is SQLite FTS5 keyword/BM25 search), and only
four non-Python tree-sitter grammars are installed. Run `pipx runpip codevira
list` or `du -sh ~/.codevira` to measure your own install.

## Where to read next

- [`docs/plans/v2.2.0.md`](plans/v2.2.0.md): the plan behind the lean (no
  vector database) design. Historical; the 2.2.0 numbers in it are not
  re-measured on 4.3.0.
- [`CHANGELOG.md`](../CHANGELOG.md): the user-visible diff per release.
- [`docs/troubleshooting/`](troubleshooting/): common issues and recovery.
- [`docs/vs-other-memory-tools.md`](vs-other-memory-tools.md): how codevira
  compares with other memory tools.
