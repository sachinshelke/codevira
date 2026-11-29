# Migrating to Codevira

## Upgrading to 4.3.0

No manual steps. Restart your IDE after upgrading so its server reloads.

- **The roadmap moves into the project**, to `.codevira/roadmap.yaml`, the first
  time it is read. A copy kept in `~/.codevira/projects/<key>/` is adopted once
  and renamed to `roadmap.yaml.moved-into-project`, never deleted. If the
  project's own file differed, it is kept as `roadmap.yaml.before-adoption`. In
  a team repo (`init --shared`) the roadmap is then committed like the decision
  log.
- **A server whose project folder is gone now refuses** with
  `project_folder_missing` instead of saving into a recreated folder. Reopen the
  project from its new location. A linked git worktree whose main checkout
  moved asks for `git worktree repair`.
- **`write_session_log` records the decisions you pass it.** Give the `id` of a
  decision you already recorded to link it instead of recording it again.
- **`codevira export --format sql` refuses** when it would miss decisions. Use
  the JSON export.
- **If you renamed a project before upgrading**, its roadmap is still under the
  old key: run `scripts/codevira-memory restore <new folder>` from a checkout of
  this repository.
- **Restart every AI tool after upgrading.** A server still running the old
  code now refuses tool calls with `codevira_upgraded` (nothing read or written)
  instead of loading new code into old. Servers from 4.2.0 do not have that
  check yet, so restart them before relying on them.
- **Worktree leftovers are cleaned automatically.** On the first start,
  `~/.codevira/projects/` dirs that hold only rebuildable caches (`graph.db`,
  `fixes.db`) and registry rows of git worktrees or vanished paths are removed;
  anything holding memory is kept. The list is in
  `~/.codevira/logs/prune-<time>.json`. `codevira projects` then shows one row
  per real project; `--all` shows the rest.
- **Optional: one shared Codevira for all projects.** Nothing changes unless you
  run it:

  ```bash
  codevira daemon install              # macOS: start at login, restart on crash
  codevira setup --daemon --all-projects
  ```

  Restart your AI tools afterwards. Every edited config is backed up under
  `~/.codevira/backups/client-configs/`; `codevira setup --no-daemon` (per
  project) and `codevira daemon uninstall` put things back. Claude Desktop and
  Antigravity global entries that name no project are left as they are.

## Upgrading to 4.1.0

No migration steps, no config changes, no data conversion. Upgrade and restart
your IDE.

**Do upgrade, though, if you are on 4.0.1.** That release could silently replace
a decision with its own negation. `record_decision` supersedes a strong
near-duplicate by default, the bar is Jaccard ≥ 0.75, and a sentence versus the
same sentence with `never` / `do not` removed scores 0.75–0.83 — so recording
the opposite of an existing decision retired the original instead of conflicting
with it. Only `do_not_revert` decisions were protected.

Nothing repairs itself, and there is **no un-supersede command**. The decision
log is append-only, so a supersession that already happened stays in the log.
Your text is not lost — recovery is manual:

1. `list_decisions(include_superseded=true)` to find it. The full original text
   and its amendment chain are intact.
2. `record_decision(...)` with that text to make it live again. Re-recording is
   safe now: the negation guard classifies the pair as a conflict, so it will
   not be auto-superseded a second time.

`reaffirm_decision` does **not** restore it. It stamps `reaffirmed_at` — which
is what resets a `do_not_revert` lock's soft-expiry — and returns
`success: true`, but it never clears `superseded_by`, so the decision stays
hidden from search and `list_decisions`. Use it to re-confirm a *live*
decision, not to undo a supersession.

Two smaller behaviour changes worth knowing:

- `get_session_context` now orders `recent_decisions` by recency ×
  outcome-confidence rather than write order, and adds `needs_review` +
  `review_hint` on decisions whose file changed underneath them. Both are
  additive; nothing is hidden that was previously shown.
- A workspace root that is a subdirectory of your project (opening
  `~/repo/packages/web`) now resolves to the enclosing project instead of
  falling back to the server's inherited working directory. This only affects
  setups with no `--project-dir` pin.

## Upgrading to 4.0.1

A patch release, but it removes one command and repairs the code graph. If you
are coming from 3.x, read [Upgrading to 4.0](#upgrading-to-40) below as well —
that is where the one true breaking change lives.

### Breaking: `codevira clean` is gone

`clean` read as tidy-up but was a full **uninstall**: it wiped `~/.codevira/`
(data dirs, `global.db`, snapshots, `device_id`), stripped codevira from every
IDE config, and removed the launchd service. It destroyed a real installation
when someone ran `yes | codevira clean` believing it pruned the registry. Its
two jobs are now separate commands, and `codevira clean` errors with
`invalid choice: 'clean'`.

| You used to run | Run instead |
|---|---|
| `codevira clean --ghosts` / `--orphans` / `--legacy` | `codevira prune --ghosts` / `--orphans` / `--legacy` |
| `codevira clean` (to remove everything) | `codevira uninstall` |

Check your scripts and any CI that calls it. `prune` never touches decisions,
IDE configs or hooks; `uninstall` still requires typing `uninstall` to confirm.

### What happens automatically (you do nothing)

- **The code graph rebuilds itself once, if it needs to.** Before 4.0.1,
  import resolution only recognised projects laid out as `src/`, so any other
  layout built **zero import edges** and `get_impact` answered "blast radius 0"
  for every file. Fixing the resolver does not repair a graph already on disk,
  so a startup migration (`v401_rebuild_import_edges`) rebuilds it in the
  background the first time the server starts. It fires **only** on the broken
  shape — a graph with nodes but no import edges — so a healthy project pays
  nothing, and it runs on a daemon thread, so startup is never blocked. You can
  still force it yourself with `codevira index --full`.
- **`codevira init --shared` now actually shares.** It previously added
  `.codevira/` to `.gitignore` while reporting team mode, so `git add
  .codevira/` silently staged nothing and teammates received no memory. If you
  ran it before and wondered why, **re-run `codevira init --shared`** — it
  repairs the stale ignore line in place. The default (non-shared) behaviour is
  unchanged: memory stays per-machine.
- **An installed IDE with an empty config file is detected again.** Antigravity
  ships a 0-byte `mcp_config.json` until its first server is added; `setup`
  required valid JSON and so skipped it silently. No action needed — just
  re-run `codevira setup` if Antigravity was missing from your "Detected:" line.

### Verifying the upgrade

```bash
codevira doctor
codevira index --full         # optional; the startup migration does this for you
```

`get_impact` on a file with known callers should now report a non-zero blast
radius. If it reports 0 on a file you know is imported elsewhere, the graph has
not been rebuilt yet — run `codevira index --full` once.

---

## Upgrading to 4.0

**Take a snapshot first. Then `pipx install --upgrade codevira`.**

```bash
codevira memory snapshot --all-projects --note "before 4.0"
pipx install --upgrade codevira
```

That first line is new in 4.0 and it is the one manual step we ask for.
`.codevira/` is gitignored, so `git revert` has never been able to undo a
bad upgrade of your memory store. `codevira memory undo` now can — but
only if a snapshot exists, and the upgrade is the moment you want one.

If something goes wrong at any point below:

```bash
codevira memory undo --all-projects
```

The current state is captured before the restore, so the undo is itself
undoable.

### The one breaking change: `global.db` gains a `tenant` column

This is the only change in 4.0 that **cannot be downgraded**. Everything
else is additive.

`~/.codevira/global.db` holds cross-project state — distilled
communication preferences, learned rules. Every row used to be implicitly
"the person whose `$HOME` this is". That is correct on a laptop and wrong
on a shared home: a CI runner where several people's jobs run as one OS
user, a devcontainer with a baked `$HOME`, or codevira running
server-side.

- **On a single-user machine, you will not notice.** Existing rows are
  migrated to the tenant `local`, which is what they already were. Reads
  and writes behave exactly as before.
- **If you share a home directory**, set `CODEVIRA_TENANT` per person.
  Preferences and rules are then scoped and no longer bleed between you.
- **The downgrade caveat:** a 3.x client has no `WHERE tenant` clause. On
  a *shared* home, rolling back to 3.x would let it read everyone's rows
  as its own. On a single-user machine, rolling back is harmless.

The migration preserves every row — it verifies the count and rolls back
rather than completing a migration that would lose data.

### Breaking: 15 MCP tools were removed (52 → 37 defined; 36 are advertised today)

Each was cut on measured usage across 4,203 transcripts, not on taste.
**If you call these from a script or a custom agent, they will now fail:**

| Removed | Replacement |
|---|---|
| `consensus_check`, `consensus_status`, `consensus_propose_supersession`, `consensus_resolve` | `origin_of(decision_id)` still gives provenance |
| `reflect`, `get_reflections`, `list_reflections` | — (no replacement; the subsystem is gone) |
| `spatial_nearby`, `spatial_heat`, `spatial_neighborhood`, `spatial_affordances` | `get_impact(file_path)` for structural neighbours |
| `distill_preferences`, `search_preferences` | — |
| `get_code`, `get_signature` | Read the file; both measured **zero** calls in 2.5 months |

The CLI subcommand `codevira tune-weights` is also gone.

**Nothing you recorded is deleted.** These are read/write *surfaces*; the
underlying `.codevira/*.jsonl` files are untouched, and `codevira export`
still includes everything.

### Default-behaviour changes worth knowing

- **Commit-time enforcement is available and defaults to blocking.**
  `codevira engine install-git-hook` installs a `pre-commit` hook that
  runs your locked decisions against staged changes. This is how
  enforcement reaches editors other than Claude Code — they all commit
  with git. It is **not installed automatically**; you opt in per repo.
  Once installed: `git commit --no-verify` overrides a single commit,
  `CODEVIRA_GIT_HOOK_MODE=warn` (or `off`) changes it globally. Merge
  commits are never blocked.
- **`session_log_enforcer` blocks by default** (it warned before). A
  session that ships commits without a `write_session_log` call is asked
  to write one before stopping. A second consecutive block degrades to a
  warning, so a session that genuinely cannot log still finishes. Set
  `CODEVIRA_SESSION_LOG_ENFORCER_MODE=warn` for the old behaviour.

### New environment variables

| Variable | Default | What it does |
|---|---|---|
| `CODEVIRA_HOME` | `~/.codevira` | Relocates the entire global data dir. Useful for separate profiles, containers with a read-only `$HOME`, and CI runners that must not share state. |
| `CODEVIRA_TENANT` | `local` | Scopes `global.db` preferences and rules to a person. Set it per user on a shared home. |
| `CODEVIRA_NO_NETWORK` | unset | Absolute kill switch for the one outbound call codevira makes (a PyPI version check). Checked before any config file. |
| `CODEVIRA_DEVICE_ID` | auto | Overrides the persisted machine id. For containers where `$HOME` is a fresh layer each run. |
| `CODEVIRA_GIT_HOOK_MODE` | `block` | `warn` / `off` for the commit-time hook. |

### What happens automatically (you do nothing)

- **Records gain `device_id` and `uid`.** New writes carry a stable
  machine identity and a content-addressed record id. **Existing records
  are never rewritten** — a pre-4.0 record's `uid` is derived from its
  content on read, so nothing on disk changes and nothing is
  back-filled. (Back-filling `device_id` would falsely attest which
  machine wrote a record that predates the field.)
- **Amendments now record who made them.** `mark_protected`, `reaffirm`,
  `mark_outdated`, `set_flag` and `supersede` previously wrote anonymous
  rows, which is why a supersession chain could land on the wrong
  engineer's decision after a two-host merge. Existing amendments stay
  as they are.
- **`global.db` schema migration** runs on first open, as described above.

### Verifying the upgrade

```bash
codevira doctor
codevira memory list          # your pre-upgrade snapshot should be here
```

---

## Upgrading to 3.7.0

**Just `pipx install --upgrade codevira`. There are no manual steps.** The
upgrade is automatic and non-breaking — codevira migrates itself.

### What happens automatically (you do nothing)

The first time your IDE launches codevira after the upgrade, a startup
self-heal runs. It's version/ledger-gated (each step runs at most once),
lock-protected (two IDE windows can't race), backup-first, and
failure-isolated (it can never block startup):

- **Pre-3.7 decision-id collisions are repaired.** If a shared repo's
  `decisions.jsonl` carried two records minted with the same id (one silently
  shadowed on read), codevira repairs it deterministically. `decisions.jsonl`
  is backed up first (`.bak-pre-v370`), and the rewrite goes through the same
  exclusive lock + atomic replace a normal write uses — **safe even while you're
  actively coding** (a concurrent `record_decision` is serialized, not lost).
- **The decision-log git merge driver is installed**, so future cross-engineer
  id collisions resolve automatically on `git merge` / rebase.
- **A stale per-project MCP entry is cleaned up** — but only when a single
  global entry already exists, so a per-project-only setup is never orphaned.

No data migration: existing `.codevira/decisions.jsonl` and
`~/.codevira/global.db` are read as-is; the on-disk schema is unchanged.

### Default-behavior changes worth knowing

- **Opt-in project tracking (no more silent auto-adopt).** Codevira now tracks
  only projects you explicitly `codevira init`. Your existing tracked projects
  keep working with **zero migration** — a committed in-repo
  `.codevira/config.yaml` grandfathers them in. What changes: a project you
  merely open in your IDE (but never `init`) stays **inert** — its tools return
  a "run `codevira init`" hint instead of silently creating a
  `~/.codevira/projects/<key>/` dir. This is what stops `~/.codevira/projects/`
  from filling with dirs you never chose. To restore the old
  track-everything behavior set `CODEVIRA_AUTO_ADOPT=1`; existing stray dirs are
  left untouched (a future `codevira untrack` will clean them up).
- **Single user-scope MCP registration (superseded in 4.3.0: Claude Code,
  Claude Desktop and Antigravity now get a per-project entry that pins
  `--project-dir`; only Cursor keeps one shared entry).** `codevira init` registered ONE
  user-scope `codevira` server that resolves the active project from your
  editor's workspace roots at runtime, instead of a per-project entry — so N
  projects no longer create N codevira entries. Re-running `init` now also
  removes any stale per-project entry it wrote in an earlier version, so you
  never end up with a duplicate. Opt back into per-project with `codevira init
  --per-project` (or `CODEVIRA_INIT_PER_PROJECT=1`).
- **Supersede-on-write.** `record_decision` now *supersedes* a strong,
  unprotected near-duplicate instead of appending a parallel twin (append-only
  and reversible — the audit trail is preserved). Protected (`do_not_revert`)
  near-duplicates are never auto-superseded. Restore the old append-a-twin
  behavior with `force=True` or `CODEVIRA_SUPERSEDE_ON_RECORD=0`.

New tool: `mark_decision_outdated(decision_id, reason)` — retire a decision
with no successor (protected decisions need `force=True`).

### Verifying / manual fallback (not normally needed)

`codevira doctor` gains a `merge_driver` check and a `decision_collisions`
check. If you ever want to force the collision repair by hand (the startup
heal does it for you), run `codevira repair-ids --apply`.

## Upgrading to 3.0.0

**v3.0.0 is a tool-surface contraction.** Existing `.codevira/`
data (decisions, sessions, roadmap, manifest, AGENTS.md) is
fully compatible — no on-disk migration needed. What changes is
the MCP tool surface your AI sees + a few CLI subcommands that
were renamed or removed.

### What to do after `pipx install codevira==3.0.0`

```bash
# 1. Force-reinstall to pick up the new wheel (3.0.0 dropped chromadb
#    transitive deps; pipx may need the explicit force).
pipx install --force codevira==3.0.0

# 2. Re-run setup. v3.0.0 hardened IDE auto-detection — re-detection
#    + re-registration keeps the per-IDE configs consistent with the
#    new behavior.
codevira setup -y

# 3. Verify health on every project you use codevira on.
cd /path/to/your-project
codevira doctor   # every check should pass
```

### What's removed in v3.0.0 (breaking)

The 2026-05-22 surface-cut audit deleted 21 MCP tools and 8 CLI
subcommands that nobody called in real-world usage. Full list in
`docs/surface-cuts-2026-05-22.md`. Highlights:

- **MCP tools deleted:** `start_changeset` / `update_changeset_progress` /
  `complete_changeset` / `list_open_changesets`,
  `record_preference` / `search_preferences` / `delete_preference`,
  `record_learned_rule` / `search_learned_rules` / `retire_rule`,
  `record_project_maturity` / `query_project_maturity`,
  `list_nodes` / `add_node` / `update_node` / `export_graph`,
  `record_decisions` (batch — use `record_decision` in a loop),
  `write_session_logs` (batch — same),
  `mark_decision_protected` (use `supersede_decision(..., do_not_revert=True)`
  for the same flip + an audit trail).
- **CLI subcommands deleted:** `heal` (use `reset`), `budget`,
  `agents`, `hooks`, `register`, `configure`, `report` (folded into
  `doctor`), `calibrate`.
- **Per-IDE nudge files collapsed.** v2.x wrote `CLAUDE.md` /
  `GEMINI.md` / `.windsurfrules` / `.cursorrules` etc. v3.0.0 wrote
  exactly one nudge file: `AGENTS.md`. (Later releases re-added a small set of
  per-tool files: today `codevira setup` writes `AGENTS.md` plus `CLAUDE.md`,
  `GEMINI.md`, `.cursor/rules/codevira.mdc` and
  `.github/copilot-instructions.md` for the tools it detects; see
  `codevira setup --help`.)

If your CI / scripts depended on any of the removed tools / commands,
they need to be rewritten before upgrading.

### What's new (non-breaking)

- **`codevira uninstall`** — reverses every system write made by
  `init` / `setup`. Drops the MCP entry from `~/.claude.json`, deletes
  `~/.claude/hooks/codevira-*.sh`, strips codevira-tagged
  registrations from `~/.claude/settings.json`, removes per-project
  `.codevira/` + `.codevira-cache/` dirs, and strips the codevira
  marker block from each project's `AGENTS.md` (preserves user
  content outside the markers byte-for-byte). Optional
  `--keep-data` skips per-user `~/.codevira/`.

- **`codevira setup --force`** — escape hatch for the rare case
  where codevira's IDE detector misses an install (portable binary
  not on PATH, non-standard config location). Without `--force`,
  passing `--ide cursor` on a machine where Cursor isn't
  auto-detected raises a clear error instead of silently failing.

- **Storage layer concurrent-write safety** (RC audit hardening,
  rounds 2 + 3). Every on-disk write in the product surface now
  goes through `mcp_server/storage/atomic.py` — crash-safe atomic
  writes + Posix `fcntl.flock` (Windows sentinel-file fallback).
  Two `codevira` MCP server processes (Claude Desktop + Cursor
  running side by side) writing to the same project no longer race
  on `manifest.yaml` / `roadmap.yaml` / `AGENTS.md`. See
  `docs/plans/v3.0.0.md` for the full RC-audit story and
  `tests/storage/test_concurrent_writes.py` +
  `tests/storage/test_cross_process_writes.py` for the regression
  guards.

### Known limitations carried into v3.0.0

See [ROADMAP.md § Known limitations](ROADMAP.md) — short version:

1. The code graph still lives at `<data_dir>/graph/graph.db`
   (centralized) rather than the documented v3.0.0 spec location
   `<project>/.codevira-cache/graph.sqlite`. Runtime is correct;
   reconciliation is a v3.1 follow-up.
2. No decision-input sanitization (null bytes / 1 MB text /
   `../../etc/passwd` in `file_path` all accepted today).
3. Cross-process file locking tested on macOS + Linux CI;
   Windows sentinel-file path verified via unit-test simulation
   but not yet exercised on real Windows under load.

---

## Upgrading to 2.2.0

**v2.2.0 is a clean-break upgrade. No automatic migration from v2.1.x decisions.**

Why no migration: v2.2.0 moves decisions from `~/.codevira/projects/<key>/
graph.db` (binary SQLite per-user) into `<repo>/.codevira/decisions.jsonl`
(text per-repo, committed to git). Auto-migrating would silently rewrite
the user's repo + commit a binary-derived blob; we explicitly avoid that.

### What to do on each project after `pipx install codevira==2.2.0`

```bash
cd /path/to/your-project
codevira init             # scaffolds .codevira/, updates AGENTS.md + .gitignore
git add .codevira/ AGENTS.md .gitignore
git commit -m "Add codevira v2.2.0 in-repo memory"
```

That's it. Future `record_decision` calls write to `.codevira/decisions.jsonl`.

### Preserving v2.1.x decisions (optional)

> **Removed.** `codevira archive-legacy` was cut after v2.2.0 and has no
> implementation today — it errors with `invalid choice`. There is no
> supported one-shot export of a v2.1.x `graph.db`. If you still have one
> and need its contents, read it directly with `sqlite3`; the active
> decision pool is unaffected either way.

It was never a migration — the entries didn't enter the active decision
pool, didn't appear in search, and didn't update AGENTS.md.

### What's removed in v2.2.0

| Feature | v2.1.x | v2.2.0 |
|---|---|---|
| ChromaDB / sentence-transformers / torch | runtime deps | **removed** |
| `search_codebase` MCP tool | semantic code search | **removed** (agents grep + Read) |
| `codevira calibrate` CLI | tune semantic thresholds | **removed** (FTS5 has none) |
| `codevira heal --decisions` | backfill embeddings | **removed** (`codevira sync` rebuilds FTS5) |
| Decision IDs as integers | `1`, `2`, `3` | string `D000001`, `D000002` |
| Cross-session inject mode | `inject` / `off` | renamed to `relevance_inject` |
| Cross-session env vars | `CODEVIRA_CROSS_SESSION_*` | renamed to `CODEVIRA_INJECT_*` |

### What's new in v2.2.0

- **`codevira sync`** — regenerate AGENTS.md + manifest + digest + FTS5 from
  `.codevira/decisions.jsonl`. Manual / recovery path; every record_decision
  triggers regen synchronously by default.
- **`codevira observe-git`** — classify decisions as kept/modified/reverted
  from git history. Updates `digest.weight` so the relevance hook
  deprioritizes reverted decisions.
- **AGENTS.md auto-generated** with 5 KB cap, marker-bounded (preserves
  user content outside `<!-- codevira:begin -->` / `<!-- codevira:end -->`).
- **Much smaller and faster to start**: no torch / ChromaDB to install or load,
  so the install is lighter and MCP startup quicker (these were rough
  measurements at the time; none are guaranteed numbers).

See `docs/plans/v2.2.0.md` for the full architectural plan + rationale.

---

## Migrating to Codevira 2.0 (historical — May 2026)

> **Several commands below no longer exist.** `codevira agents`, `register`,
> `configure`, `hooks`, `heal`, `budget`, `report` and `calibrate` were removed
> in 3.0.0, and `clean` was removed in 4.0.1 (see the sections above). The 2.0 text
> is kept as history; do not run those commands on a current install. Use
> `codevira setup` and `codevira doctor` instead.

This section is historical reference for users upgrading directly from
1.x to 2.0 (without stopping at 2.1.x). v2.2.0 supersedes this guide
for current upgrade paths.

This guide walks through upgrading from Codevira 1.x to **2.0.0** (or
later 2.x). Codevira 2.0 is a substantial change: the memory layer becomes
**active** (intercepts every AI tool call) instead of passive (the AI looks
things up). Most upgrades are seamless — your existing data carries forward
— but a few defaults changed and one CLI command is on a deprecation path.

> **TL;DR — for the impatient.** `pipx install --upgrade codevira` picks
> up 2.0. Existing `~/.codevira/global.db` migrates safely (idempotent
> dedup runs once on first connect). Three default-behavior changes: `init`
> now indexes all source/config/docs extensions; `agents` only renders for
> detected IDEs; `register` is deprecated (use `setup`). No data loss.

---

## Table of contents

1. [Compatibility matrix](#compatibility-matrix)
2. [Step-by-step upgrade](#step-by-step-upgrade)
3. [What changed in 2.0 — the short list](#what-changed-in-20--the-short-list)
4. [Behavior changes that may surprise existing users](#behavior-changes-that-may-surprise-existing-users)
5. [Deprecations and the `register` removal timeline](#deprecations-and-the-register-removal-timeline)
6. [What's the same and just works](#whats-the-same-and-just-works)
7. [New 2.0 features you should know exist](#new-20-features-you-should-know-exist)
8. [Troubleshooting common upgrade issues](#troubleshooting-common-upgrade-issues)
9. [Rollback to 1.8.0 if needed](#rollback-to-180-if-needed)

---

## Compatibility matrix

| You're on | Upgrade path | Data migration | User action |
|-----------|--------------|----------------|-------------|
| **1.6.x** | `pipx install --upgrade codevira` | Auto on first run | Run `codevira setup` once |
| **1.7.x** | Same | Auto on first run | Run `codevira setup` once |
| **1.8.0** | Same (last 1.x on PyPI) | Auto on first run | Run `codevira setup` once |
| **1.8.1** | (was internal-only; never on PyPI) | Already 2.0-shaped | Run `codevira setup` once |
| **fresh install** | `pipx install codevira` | None | Run `codevira setup` |

If you previously installed the `2.0.0rc1` release candidate via
`pip install --pre codevira`, plain `pipx install --upgrade codevira`
moves you to the 2.0.0 final.

---

## Step-by-step upgrade

### 1. Install 2.0.0

```bash
# Recommended: pipx (isolated venv)
pipx install --upgrade codevira

# OR pip (in your project's environment)
pip install --upgrade codevira

# Verify
codevira --version    # codevira 2.0.0
```

### 2. Run setup once to refresh per-IDE configs

The setup wizard is the v2.0 successor to `register`. It detects every AI
tool installed on your machine, configures all of them with codevira, and
installs the lifecycle hooks that power the v2.0 hero policies.

```bash
codevira setup -y         # non-interactive; -y to skip the confirmation prompt
```

This writes:
- `~/.claude.json` (Claude Code MCP entry)
- `~/Library/Application Support/Claude/claude_desktop_config.json`
- `~/.codeium/windsurf/mcp_config.json`
- `~/.gemini/antigravity/mcp_config.json`
- `~/.claude/hooks/codevira-*.sh` + registration in `~/.claude/settings.json`
- Per-project nudge files: `CLAUDE.md`, `AGENTS.md`, `.cursor/rules/codevira.mdc`,
  `.windsurfrules`, `GEMINI.md`, `.github/copilot-instructions.md` (only the
  ones for IDEs detected on your machine — see [P1-1 in the changelog](CHANGELOG.md))

It is **idempotent** — re-runs only touch what changed. Safe to run anytime.

### 3. Verify health

```bash
codevira doctor       # expect all ✓ or ⚠ with actionable hints, 0 ✗
```

If `doctor` reports `⚠ ghost_projects N of M project dir(s) are ghosts`,
that's leftover state from earlier installs. Clean it up:

```bash
codevira projects --ghosts-only        # list them
codevira prune --ghosts                # remove them (preserves tracked projects)
```

### 4. (Optional) Restart your AI tool

Claude Code, Cursor etc. load the MCP server **once at session
start**. After upgrade, restart the AI tool so it picks up the 2.0
binary + the new lifecycle hooks.

---

## What changed in 2.0 — the short list

### Activated (new in 2.0)
<!-- codevira-lint: historical -->

* **10 hero policies** intercept every AI tool call (`Edit`, `Write`,
  `UserPromptSubmit`, `SessionStart`) and route through the engine.
  Policies block / warn / inject context as appropriate. Set
  `CODEVIRA_ENGINE=0` to kill-switch all policies in one env var.

* **Cross-tool universality.** One `codevira setup` command configures
  Claude Code, Cursor, Antigravity, OpenAI Codex, GitHub
  Copilot, Continue.dev, and Aider — each in the right config file with
  the right schema. No per-IDE script.

* **`codevira projects`** — the canonical "what does codevira know about
  this machine?" command. `--json` for scripting, `--ghosts-only` to find
  half-initialised data dirs.

* **`codevira hooks list / uninstall`** — admin commands so removing
  Claude Code lifecycle hooks no longer requires hand-editing
  `~/.claude/settings.json`.

* **`codevira insights` / `codevira replay`** — git-grounded outcome
  tracker. Shows which past decisions held up vs got reverted; surfaces
  emerging style preferences inferred from your post-edit corrections.

### Improved (existing tools, better behavior)

* **`search_codebase`** falls back to structural matches (filename +
  symbol substring) when the semantic index isn't built — instead of
  erroring out with "Reinstall codevira."

* **`get_node` / `get_impact` / `query_graph`** distinguish three failure
  modes ("no graph DB" / "graph empty" / "file not in populated graph")
  with the right `fix_command` per case.

* **`get_decision_confidence`** exposes counts so you understand WHY
  `total_decisions: 0` (most common cause: decisions recorded without
  `file_path=` can't be classified by the git-based outcome tracker).

* **`codevira doctor`** is now genuinely read-only. It snapshots
  `~/.codevira/projects/` at entry and removes any directories that
  appeared during the run, restoring the contract docs always promised.

---

## Behavior changes that may surprise existing users

**Three defaults changed in 2.0. None are destructive — all are
opt-out-able if you want the legacy behavior.**

### 1. `codevira init` indexes everything by default
<!-- codevira-lint: historical -->

Pre-2.0, a Python project got `file_extensions: ['.py']` and silently
dropped `.yaml`, `.md`, `.html`, `.json`, etc. Polyglot projects lost
half their files.

**Now:** the union of every common source / config / docs extension
(~75 total) is indexed by default. Pass `--single-language` for the
legacy single-language narrowing.

```bash
# new default — indexes .py + .ts + .yaml + .md + .html + .go + ...
codevira init

# legacy behavior (only the dominant language's extensions)
codevira init --single-language
```

**Impact on existing projects:** ZERO until you re-run `init`. Existing
`config.yaml` files keep working as-is. To get the new wide indexing on
an existing project, run `codevira configure` (interactive picker) or
`codevira configure --extensions .py,.ts,.yaml,.md` (explicit list).

### 2. `codevira agents` only renders for detected IDEs
<!-- codevira-lint: historical -->

Pre-2.0, `agents` rendered nudge files for every supported IDE
regardless of whether it was installed on your machine. Files appeared
in `.cursor/`, `.github/copilot-instructions.md`, etc., even if you
didn't use those tools.

**Now:** `agents` defaults to **detected IDEs only**. Pass `--ide=all`
to restore the legacy "render for everything" behavior.

```bash
# new default — only generates files for IDEs you actually have
codevira agents

# legacy behavior — generate for every supported IDE
codevira agents --ide=all
```

**Impact on existing projects:** existing nudge files aren't deleted.
But re-running `codevira agents` won't refresh nudge files for IDEs
you don't have installed. To force a refresh of all of them, use
`--ide=all`.

### 3. `codevira register` is deprecated; use `codevira setup`

`codevira register` was the v1.x command that injected MCP server
config into IDE config files. v2.0 introduces `codevira setup` which
does that **plus** installs the Claude Code lifecycle hooks **plus**
writes per-IDE nudge files — all in one prompt.

**Now:** `register` still works in 2.0.x and prints a deprecation hint.
**It will be removed in v2.1.** Switch to `setup` at your convenience.

```bash
# v1.x — still works in 2.0.x but deprecated
codevira register

# v2.0+
codevira setup
```

If you're scripting `register` in CI, plan to migrate before v2.1.

---

## Deprecations and the `register` removal timeline

| Version | `codevira register` |
|---|---|
| 2.0.x | Works; prints deprecation hint pointing at `codevira setup` |
| **2.1.x** | **Removed** — invocation errors with "use `codevira setup` instead" |
| 2.2.x+ | Gone for good |

There are no other deprecations in 2.0.0. See the [v2.0.0 known limitations
section](ROADMAP.md#-v200-known-limitations-rc5-audit--post-launch-surfacing)
for the design-tension items listed at the time.

---

## What's the same and just works

These didn't change in 2.0 — your existing scripts / configs / data work
unchanged:

* **`~/.codevira/global.db`** schema unchanged. All your registered
  projects, learned preferences, learned rules, decisions — all still
  there. A one-shot dedup migration runs on first connect (idempotent;
  no-op on already-clean DBs).
* **`~/.claude/hooks/codevira-*.sh` shell scripts** unchanged. They
  invoke the codevira binary via `${HOME}/.local/bin/codevira`, so they
  pick up the 2.0 binary automatically once pipx finishes the upgrade.
* **`.codevira/config.yaml`** schema unchanged. Existing per-project
  configs work. (Optional new key: `cross_session_mode: off` to disable
  the per-prompt context-injection block — see [P0-F in the
  changelog](CHANGELOG.md).)
* **All MCP tool surfaces backward compatible.** Existing fields
  preserved in every response; new fields added (e.g., `fix_command`
  on error responses) but nothing renamed or removed.
* **`get_session_context`, `search_decisions`, `record_decision`,
  `get_roadmap`, `complete_phase`** etc. — all the same shapes you've
  been calling.

---

## New 2.0 features you should know exist

If you've been using codevira 1.x, here's what's worth trying once
you're on 2.0:

### `codevira projects`

```bash
codevira projects                    # human-readable table
codevira projects --json             # machine-readable
codevira projects --ghosts-only      # only incomplete project dirs
```

Shows every project codevira knows about, classified as `tracked` /
`ghost` / `orphan` / `stale`. Pairs with `prune --ghosts` for surgical
cleanup.

### `cross_session_mode` per-project opt-out

The Hero 5 (Cross-Session Consistency) policy injects a
"prior decisions you may want to consider" block on every
`UserPromptSubmit` — ~1 KB of relevant prior decisions. Useful for
some projects, noise for others.

```yaml
# .codevira/config.yaml
project:
  cross_session_mode: off       # disables the per-prompt injection
  cross_session_max_inject: 2   # OR keeps it but caps at 2 entries (default 5)
```

Or via env var: `CODEVIRA_CROSS_SESSION_MODE=off`.

### `codevira insights` and `codevira replay`
<!-- codevira-lint: historical -->

```bash
codevira insights              # 7-day summary of stable + reverted decisions
codevira insights --since 30d --top 10
codevira replay                # 30-day decisions timeline
codevira replay --format html --out timeline.html
```

Powered by Hero 8 (Decision Replay) and Hero 10 (AI Promotion Score).
For these to produce signal, decisions need to be recorded with
`file_path=...` so the git-based outcome tracker can classify them as
kept / modified / reverted across subsequent commits.

### `codevira doctor` health check

```bash
codevira doctor
codevira doctor -v             # verbose: include details under each WARN/FAIL
```

Use this whenever something feels off. Each WARN/FAIL ships with a
concrete `fix_command` you can run.

---

## Troubleshooting common upgrade issues

### `claude mcp list` shows `✗ Failed to connect` for codevira after upgrade

**Cause:** the MCP server in any open Claude Code conversation was
loaded with the v1.x binary; replacing the on-disk binary disconnects
the running process.

**Fix:** restart Claude Code. New conversations get the 2.0 binary.

### `codevira doctor` reports ghost projects

**Cause:** leftover state from earlier installs (or from the v1.6
auto-init flow that didn't always complete its bookkeeping).

**Fix:**
```bash
codevira projects --ghosts-only        # see what's flagged
codevira prune --ghosts                # remove them
```

This preserves all your `tracked` projects and their indexes — only
removes the half-initialised ones.

### `pipx upgrade codevira` says "already at 1.8.0" instead of upgrading

**Cause:** pipx may have a stale cache or the wrong Python interpreter
on your system pointing at the old install.

**Fix:** force reinstall:
```bash
pipx install --force --upgrade codevira
# OR pin explicitly
pipx install --force codevira==2.0.0
```

### `codevira` no-args prints help instead of starting an MCP server

**Not a bug — that's a 2.0 fix.** Pre-2.0, `codevira` with no args
silently entered MCP-server stdio mode and exited with a cryptic
"No valid watched_dirs found — watcher not started". 2.0 detects an
interactive terminal and prints help instead. The MCP server still
starts when stdin is piped (i.e., when an AI tool spawns codevira
with stdio MCP transport).

### `codevira agents` no longer creates `.cursor/rules/codevira.mdc` (or some other IDE's nudge file)

**Cause:** v2.0 changed the default to render only for IDEs detected
on this machine. If Cursor isn't installed, the file isn't written.

**Fix:** explicit opt-in.
```bash
codevira agents --ide=all          # render for every supported IDE
# OR per-IDE
codevira agents --ide=cursor
```

### Tests / scripts that asserted on `search_codebase` returning `{"error": "Semantic index not found"}` now fail

**Cause:** v2.0 changed the contract. `search_codebase` now returns
`{"matches": [], "warning": "...", "fix_command": "codevira index"}`
when the semantic index isn't built — graceful structural fallback
instead of an error.

**Fix:** update the assertion to check for `warning` + empty `matches`,
not the `error` key.

### My playbook content (e.g., `get_playbook("commit")`) is empty / different

**Cause:** v2.0 changed playbook resolution to be **project-scoped
first**: `<data_dir>/playbooks/<task_type>/` then
`<project_root>/.codevira/playbooks/<task_type>/`, then bundled
defaults. Bundled defaults are Python-shaped — they're SKIPPED for
non-Python projects with a clear warning.

**Fix:** if your project is non-Python and you want playbooks, drop
your own templates into
`<project>/.codevira/playbooks/<task_type>/<your-rule>.md`. They take
precedence over bundled defaults.

---

## Rollback to 1.8.0 if needed
<!-- codevira-lint: historical -->

If 2.0 causes a real problem and you need to fall back:

```bash
# 1. Reinstall the last stable release
pipx install --force codevira==1.8.0

# 2. Re-register (1.x command — 2.0's `setup` writes config in the same
#    place but with the new schema. Reverting `setup` → `register` keeps
#    the IDE configs talking to the right binary.)
codevira register

# 3. Restart your AI tools so they pick up the 1.8.0 binary
```

Your `~/.codevira/global.db` is forward-compatible with both — the dedup
migration v2.0 runs is idempotent and doesn't change column shapes.

If rolling back, please [open an issue](https://github.com/sachinshelke/codevira/issues/new?template=bug_report.md)
describing what broke. Pre-release feedback is the entire point of the rc
cycle.

---

## Reference

- **Full v2.0.0 changelog:** [CHANGELOG.md](CHANGELOG.md#200--2026-05-14--first-public-20-release)
- **Long-form release notes:** [RELEASE_NOTES.md](RELEASE_NOTES.md)
- **Roadmap (what's coming in v2.1):** [ROADMAP.md](ROADMAP.md)
- **Hero policy specs:** [docs/heroes/](docs/heroes/)
- **Bug reports:** [GitHub issues](https://github.com/sachinshelke/codevira/issues)
