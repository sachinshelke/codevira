# Changelog

All notable changes to Codevira MCP will be documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
This project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

**Windows works.** Earlier versions crashed on first run, every Claude Code hook failed, and
memory could be written to the wrong place or without a lock.

### Fixed (Windows)

- `init`, `setup` and `doctor` no longer crash when output is captured on a cp1252 console.
- Tool calls no longer hang: a `git` started by the MCP server could inherit the pipe the
  server was reading and never return (`get_session_context` was one such call).
- Claude Code hooks run: they are registered without a shell, so spaces in paths are safe.
  Run `codevira setup` again to replace the old entries.
- `C:\`, `C:\Windows`, `Program Files` and `C:\Users` are refused as project folders.
- File locks use the OS lock and are released if a process dies; atomic saves retry while
  another program holds the file.
- Stored paths use `/`, so decisions, the code graph and fix history match across tools.
- Every text file and pipe is read and written as UTF-8; files an older run saved in the ANSI
  code page are still read.
- The shared daemon starts, stops and restarts, including from virtualenv, pipx and uv installs.
- Duplicate-project cleanup no longer prefers the internal storage entry over the real project.
- `register-all` skips git worktrees and temporary folders.
- Shell scripts are checked out with LF line endings.
- The git commit guard now blocks changes to locked files with non-English names (any platform).
- Editor configs and Claude Code settings saved with a byte-order mark are read. One that is
  not UTF-8 is left alone; before, an editor config like that was overwritten (any platform).
- Configs saved as UTF-16 (Windows PowerShell 5.1's default) are read and written back as UTF-8.
- Every Claude Desktop config on the machine is written (classic, Microsoft Store, `Claude-Data`).
- Hook input that starts with a byte-order mark is parsed; before, a locked edit got through.
- Source files saved with a byte-order mark are indexed (Python and every tree-sitter language).
- Antigravity edits carry their old and new text to the engine, so anti-regression fires there.
- `codevira daemon stop` asks the daemon again before killing it.
- The daemon's log check no longer prints a warning every few seconds when the log is missing.
- The per-call project check stays under 1 ms where `realpath` is slow.
- The release hook and its tests run on Windows (Git Bash, `python` when `python3` is the Store stub).

### Fixed (any platform)

- Anti-regression now blocks an edit or a whole-file write that removes or disables a line a
  `fix:` commit added (e.g. `if x:` → `if False and x:`), not only deleting the fix outright.
- Anti-regression judges each part of a multi-part edit, so one part can't hide a deleted fix.
- A `fix:` commit touching several files is recorded for each file.
- A blocked Claude Code edit no longer ends Claude's turn (`continue: false` was sent with the deny).
- `init --dry-run` writes nothing.
- `get_playbook` reads task types promoted with `promote_skill_to_playbook`.

### Added

- `codevira daemon install` creates a Task Scheduler sign-in task on Windows. It runs the new
  `codevira daemon supervise`, which restarts the daemon after a crash and stops with `daemon stop`.
- Setup finds the Claude Desktop config used by the Microsoft Store build.
- A Windows job in CI.

### Changed

- Hooks load less on every platform (no `asyncio` or unused YAML support).
- Fix history lists the newer of two same-instant fixes first.

---

## [4.3.0] — 2026-11-30

**Upgrade: this release stops codevira losing memory without telling you.**
`write_session_log` had been throwing away the decisions, files and next steps
it was given since 2.2.0 while answering "logged", and renaming a project folder
could split its memory in two or swap its roadmap for a placeholder. It also
fixes the file watcher that piled up threads and kept the CPU busy
([#19](https://github.com/sachinshelke/codevira/issues/19)).

**New, opt-in: one shared Codevira for every agent and project.** Instead of one
codevira process per agent per project, `codevira daemon install` runs a single
local process and `codevira setup --daemon` points your AI tools at it. Every
request names its project, so memory still lands in the right place; a request
that names none is refused and writes nothing. `codevira setup --no-daemon`
puts your tools back exactly as they were. Nothing changes unless you run it.

**What upgrading does not repair.** Session-log content dropped before this
release is gone. A project renamed *before* you upgrade keeps its old roadmap
in `~/.codevira/projects/<old key>/`; `scripts/codevira-memory restore <folder>`
brings it back. Restart your IDE after `pipx upgrade codevira` so its server
reloads: a 4.2.0 server still running keeps the old behaviour.

### Fixed

- **A server whose project folder was moved or renamed no longer recreates the
  old folder and splits your memory in two.** A running server pinned with
  `--project-dir /x/OLD` kept serving after `/x/OLD` was renamed to `/x/NEW`;
  its next `record_decision` recreated `/x/OLD`, started a fresh store at
  `D000001` and answered `recorded: true`. Now every tool call first checks the
  bound folder (after any client re-binding, before the opt-in gate) and
  returns `{"error": "project_folder_missing", "recorded": false, ...}` for
  read and write tools alike; the next call works again, without a restart, as
  soon as the folder is back or the client reports the new one. If another
  program recreates the folder empty after this server had seen its in-repo
  `.codevira`, writes refuse too (a centralized marker no longer masks that).
  Underneath, `ensure_dirs` and `get_data_dir` raise `ProjectFolderMissingError`
  (a `ValueError`) for a root that does not exist, every project-root writer
  goes through one guarded `mkdir`, and hooks and background work degrade
  quietly (no crash-log entries). Servers already running keep the old
  behaviour until restarted.
- A linked git worktree whose main checkout was moved or renamed refuses to save,
  naming `git worktree repair`, instead of starting a second memory of its own.

- **The roadmap now moves with the project.** It was read and written in the
  centralized data dir (`~/.codevira/projects/<key derived from the absolute
  path>/`), unlike decisions, sessions, outcomes and skills, which live in
  `<project>/.codevira/`. Renaming a project folder changed the key, and
  `get_roadmap` silently served the placeholder written in-project at init; a
  later `codevira prune --orphans` would then delete the only real copy. The
  roadmap is now always `<project>/.codevira/roadmap.yaml` (a linked git
  worktree uses the main worktree's, like the rest of the memory), so
  `codevira export setup` bundles it too, and JSON `codevira export` fills its
  `phases` table from it (`table_sources.phases == "roadmap"`).
  An existing centralized roadmap is adopted once, non-destructively, on first
  roadmap access or server start: it wins over a differing in-project file
  (which is kept as `roadmap.yaml.before-adoption`, numbered if that exists),
  the in-project file is written and fsynced first, and the centralized file is
  renamed to `roadmap.yaml.moved-into-project`, never deleted. If an older
  codevira still running recreates the centralized file, it is ignored and
  reported once. A project already renamed before upgrading is not repaired:
  the old centralized dir is keyed by the old path and is not adopted.
  The legacy in-repo to centralized migration no longer copies the roadmap.

- **A git worktree is no longer a project.** Every `git worktree add` (Claude
  Code makes one per agent under `.claude/worktrees/`) used to get its own
  entry in `~/.codevira/projects/` and in `codevira projects`: one machine
  listed 106 projects, 86 of them worktrees, with 165 `*_worktrees_*` cache
  dirs, 152 for worktrees long gone. A linked worktree now belongs to its main
  checkout: no top-level project dir, no `global.db` row (`register_project`
  refuses one), `codevira init` there points you at the main checkout, and the
  main checkout's opt-in covers its worktrees. Their rebuildable caches (code
  graph, index lock) live in `<main project dir>/worktrees/<worktree>/graph/`;
  the git fix history is shared at the main project. Memory already went to the
  main checkout and does not move. `CODEVIRA_WORKTREE_ISOLATED=1` keeps the old
  per-worktree behaviour.
  Cleanup is automatic. At server start (and when the shared daemon first binds
  a project), in the background and at most once a day per project, caches of
  worktrees that no longer exist, or untouched for 30 days
  (`CODEVIRA_WORKTREE_CACHE_TTL_DAYS`), are deleted; a worktree `git` reports as
  locked, the one in use, and anything that is not rebuildable cache are kept,
  and nothing outside `worktrees/` is ever touched. Once, on first start after
  upgrading (and daily after), `~/.codevira/projects/` dirs that are not a
  tracked project's and hold only `graph.db` / `fixes.db` and their side files,
  index locks or vector indexes are removed, together with `global.db` rows of
  worktrees and of paths that no longer exist with no memory under them. A dir
  holding anything else (a roadmap, decisions, a config, an unknown file) is
  kept and listed in the manifest `~/.codevira/logs/prune-<time>.json`, which
  records everything removed. `codevira projects` lists real projects with a
  worktree-cache count, hides stale and cache-only rows and says how many
  (`--all` shows them); `codevira doctor` counts the same way. Read-only tools
  (`get_node`, `get_impact`, `query_graph`, `get_session_context`) no longer
  create a project's graph directory when nothing is indexed yet.

- **`write_session_log` discarded most of what it was given.** It requires
  `decisions`, `files_changed` and `next_steps`, and since 2.2.0 it stored none
  of them while answering "logged". All three are now kept. Each decision is
  also recorded, so `search_decisions` finds it, unless it repeats one that is
  already there, in which case the log links to it. `get_session_context` shows
  the latest log's next steps. Logs written before this release cannot be
  recovered; decisions made with `record_decision` were never affected.

- **The file watcher piled up threads and kept the CPU busy**
  ([#19](https://github.com/sachinshelke/codevira/issues/19)). Once a reindex
  took longer than the 2 s debounce, every save queued another thread behind it
  and each ran its own pass. There is now at most one reindex running, plus one
  more if files changed meanwhile. The circuit breaker is checked again after
  waiting, and a save made while it is open is indexed when it closes.
- **Several Codevira processes on one project no longer collide on the index.**
  Reindexes are serialized across processes with a file lock, which the OS
  releases if its holder dies. `codevira index` waits up to 30 s for one.
- A file whose reindex failed was marked as indexed and not picked up again
  until its next change.

### Changed

- Found by an adversarial review before release: `codevira prune --orphans`
  keeps a data dir whose roadmap was never moved into its project, a session
  log that repeats a decision and asks to lock it now locks it, secrets nested
  in a session log or a tag are scrubbed, GitHub, Slack and Anthropic tokens
  are recognised as secrets, and new lock files are ignored by git.
- `codevira export --format sql` refuses, and writes nothing, when the JSONL
  store holds rows its legacy source lacks. On every 3.x+ project it had been
  reporting success over a dump with 0 decisions. Use the JSON export.
- Releases can no longer be published over a failing or unchecked CI (G1.9), or
  with evidence gathered for a different commit. 4.2.0 was: its Python 3.10 CI
  job stopped at a test-only import and ran nothing.

### Added

- **A server whose codevira was upgraded under it stops instead of mixing versions.**
  `pipx upgrade` rewrites the package while AI tools keep their servers running;
  the old process then lazily imported new modules (a 4.2.0 watcher crashed on
  a 4.3.0 call). Every tool call now checks, with one `stat`, that the package
  on disk is still the one the process loaded; if not it returns
  `codevira_upgraded` and reads or writes nothing, and background reindexing
  stops. The shared daemon restarts itself on the same check, so a reinstall of
  the same version counts too.
- **`codevira daemon`: one local process serves every agent and project.**
  `run`, `start`, `stop`, `restart`, `status [--json]`, `install`/`uninstall`
  (macOS launchd agent `com.codevira.daemon`, restarts on crash), `token` and
  `rotate-token` (takes effect without a restart). It listens on 127.0.0.1 only,
  requires the Bearer token in `~/.codevira/daemon/token` (0600), and refuses
  any Host or Origin that is not localhost (403). The project comes from the
  `X-Codevira-Project` header (or `?project=`) on every request; there is no
  fallback to the daemon's own folder. Background work (indexing, watchers,
  refreshes) keeps the project that started it, each project gets its own
  watcher only while it is in use (stops after 15 idle minutes), and a slow
  call no longer stalls the others. `X-Codevira-Session` keeps each agent's
  session log separate. `start` replaces a daemon left running from an older
  version, and a running daemon restarts itself when `pipx upgrade` installs
  new code. Its log (`~/.codevira/logs/daemon.log`) is capped at 10 MB with
  two older copies kept.
- **`codevira setup --daemon` / `--no-daemon`** switch Claude Code, Cursor,
  Antigravity, Claude Desktop and Codex between their own codevira process and the
  shared one. Every file is backed up first and checked after writing; the
  token is written only to user-level config files (0600), never to files in
  the project. `--no-daemon` restores the original bytes when the file is
  unchanged since. `--dry-run` shows the plan. Codex gets one
  `[mcp_servers.<name>]` table per project in `~/.codex/config.toml` (or
  `$CODEX_HOME`); only that table is replaced as text, so your comments and
  every other line stay byte for byte. The token goes only into that user-level
  file, never into a project `.codex/config.toml`. A config that cannot be
  edited unambiguously (invalid TOML, the server defined as an inline table or
  with dotted keys) is left untouched.
- **Once the shared daemon is set up, new projects use it.** After
  `codevira daemon install` (or any `setup --daemon`), `codevira init` and plain
  `codevira setup` write the daemon entry for the project (same writers, backups
  and token rules as `setup --daemon`) and start the daemon if needed;
  `--no-daemon` on `init` keeps the old per-tool entry. Re-running `init`,
  `setup` or `register-all` no longer turns a project back to its own process:
  no writer replaces or removes a daemon entry unless asked. A worktree uses its
  main project's entry. `setup --daemon --all-projects` ends with
  "N projects now use the shared daemon, M unchanged".
- `setup --daemon` also removes the project-less `codevira` entry older setups
  wrote for Claude Desktop. It ran in limited mode (no project), and left in
  place it kept Claude Desktop starting a process of its own beside the daemon.
  It converts only Claude Desktop entries a project already had and adds none:
  Desktop chat has no project folder, so one relay per project only added
  processes. `--no-daemon` still restores the file byte for byte.
- **Upgrades keep your AI tools' entries current by themselves.** When the
  shared daemon starts on a newly installed codevira (it restarts itself after
  `pipx upgrade`), it runs the equivalent of `setup --daemon --all-projects`
  once, for projects not switched back with `--no-daemon`: same backups, and
  files already right are left untouched. `CODEVIRA_NO_AUTO_RECONCILE=1` turns
  it off.
- **A codevira process left over from before an upgrade exits by itself**
  within a minute (`CODEVIRA_STALE_CHECK_S`, `0` to disable). Such a process
  already refused every call; it only held memory until the AI tool restarted.
- **`codevira connect --project <path>`**: a small stdio bridge to the shared
  daemon for clients that can only launch a command (Claude Desktop). It starts
  the daemon if needed and reports a daemon that is down as an error instead of
  hanging.
- A decision in `write_session_log` may carry the `id` of one already recorded.
  The response reports `decision_ids`, how much was `stored`, and `warnings`.

### Changed — saving a file is about 30x cheaper

- **Saving a file no longer rebuilds the whole graph.** The watcher's reindex
  re-parsed every file and wrote about 18,000 single-row transactions, roughly
  4 to 10 seconds of CPU per save. It now re-parses only the files whose
  content changed, deletes the rows of files that are gone, and recomputes just
  the edges that depend on them (calls resolve by name across files; imports
  resolve against which files exist), all in ONE transaction. File hashes are
  still stored only after that transaction commits. The result is identical to
  a full rebuild; a randomized oracle test checks that after every pass.
- **A rescan no longer re-reads files that did not change.** Each pass used to
  read and hash every source file, look the project root up once per file and
  query each stored hash separately: 3.45 s of CPU on a 6,000-file project
  when nothing had changed. Hashes are now reused while a file's size,
  modification time and inode are unchanged (a file modified within 2 s of
  being hashed is always read again, as git does), the root is resolved once
  and stored hashes are read in one query: 0.33 s.
- **Adding or deleting a file no longer re-parses every file.** That change
  re-derives import edges project-wide, which re-parsed all 2,600 TypeScript
  files of a large project (about 11 s of CPU). Each file's import list is now
  kept by content hash, so only the resolution is redone: about 1.5 s.
- The shared daemon runs at macOS background priority on purpose, so indexing
  uses the efficiency cores and never slows your editor. Activity Monitor
  therefore shows a higher CPU percentage for the same work than a normal
  process would.
- `index --full` now stores file hashes too, so the first incremental pass
  after it no longer re-parses everything.
- Call edges now resolve a name to the lowest-id symbol of that name, so the
  graph no longer depends on file iteration order.

### Fixed — worktrees are no longer indexed

- **Worktrees and nested checkouts are no longer indexed.** `.claude/worktrees`,
  `.worktrees` and any sub-directory with its own `.git` (a file or a
  directory) are pruned by every walker that enumerates project source, through
  one shared matcher (`indexer/exclusions.py`). On one project 92% of the index
  was worktree copies. The next index pass purges rows already indexed from
  those paths.
- Skip-directory names were matched against the whole absolute path, so a
  project living under a folder named `build` or `Library` indexed nothing. They
  are matched below the project root now.

### Doctor can see the registry (C13)

**`codevira doctor --fix` now performs the 4.2.0 recovery itself.** 4.2.0
shipped the `$HOME` fix but left affected users three commands to run in the
right order — and one of them, `codevira untrack`, deletes a project's data
directory if you skip its dry-run. That is a bad thing to ask of someone whose
memory has already gone missing.

#### Added — C13 `registry_rows`, and an auto-fixer for it

`codevira doctor` had twelve checks and **none of them looked at the registry**.
C3 checks the *current* binding; C5 checks that `global.db` opens. Neither reads
the rows inside it. That is why a single bad row could make `register-all`
discover one project and discard eleven real ones while doctor reported 20 pass
/ 0 warn / 0 fail — it was not that doctor disagreed, it was that nothing it ran
could see the problem.

C13 flags any registered path that cannot be a project:

- a **refused root** — `$HOME`, a system directory. The path exists, so
  `check_ghost_projects` never sees it.
- a path inside **codevira's own home** — a data directory registered as though
  it were a project. Found on a real machine, where one project was registered
  twice, the second row pointing at its own data dir.

`codevira doctor --fix` removes those rows. The recovery is now:

```bash
codevira doctor --fix && codevira register-all
```

**The fixer removes registry rows and never a data directory, and it never
calls `untrack`.** A user wrongly bound to `$HOME` recorded their decisions
*into* `$HOME`'s data directory; untracking it as a "fix" would delete the
memory the fix exists to recover. Rows are bookkeeping and `register-all`
rebuilds them — decisions are not rebuildable. Three tests hold that line,
including one that plants a decision in the data dir and asserts it survives.

Re-registration is deliberately left to you: it rewrites every detected IDE's
config, which is a larger action than an auto-fixer should take unprompted.

**Not changed:** `is_invalid_project_root()` still allows paths inside
`~/.codevira`, so the codevira-home rule lives in C13 rather than there.
Tightening it is the more complete fix and it is not in this release —
`get_impact` puts its blast radius at **186 files**, which makes it its own
piece of work with its own migration rather than a rider on a patch.

*(Tests: `tests/test_doctor_registry_rows.py` — 14. Six mutations each turn it
red, including one that makes the fixer delete the data directory. The ghost
boundary test initially passed with its guard removed, because
`is_invalid_project_root` allows every non-existent path; it now stubs that
function so the guard is actually exercised.)*

## [4.2.0] — 2026-09-15

**If you run codevira across more than one project, upgrade.** A single rogue
registration at `$HOME` could make `register-all` discover exactly one project
and discard every real one as "nested" — measured on the maintainer's machine
as **1 found, 11 excluded**, with a plan to unregister two working entries.

**Action required if projects went missing from an IDE.** This release stops `$HOME`
being registered as a project, but it does not repair a registration that is
already wrong — no startup migration prunes the bad row. Run `codevira
register-all --dry-run` (read-only): if it reports one project at your home
directory and your real ones as *excluded nested*, that is this bug.

Then run `codevira untrack --dry-run "$HOME"` and **read it**, because
`untrack` removes the project's data directory as well as its registry entry —
if you were wrongly bound to `$HOME`, decisions recorded during that time are
in there. Copy the directory aside if you want it. Your other projects each
have their own and are unaffected. Finally `codevira untrack -y "$HOME"`,
`codevira register-all`, and restart the IDE.

`codevira doctor` does NOT detect this: its checks cover the current binding
and whether `global.db` opens, not the rows inside it.

The through-line of this release is one failure shape, found three times:
a guard that exists, is correct, and is not on the path that runs.
`paths.is_invalid_project_root()` returned the right answer in all three cases
below; the callers did not handle it. The full suite and every release gate
stayed green throughout, because the gauntlet verified that things RUN, not
that a guard is WIRED IN. Gates for that are also in this release.

Nothing here changes the observable output of a documented tool. This is a
minor rather than a patch because of `codevira reconcile` and the CI
enforcement entry point.

### Fixed — `$HOME` could be discovered as a project, hiding every real one

`discover_projects()` applied no guard against invalid roots. Codevira's own
global home is `~/.codevira`, so `$HOME` always carries a `.codevira` marker
and looks like a project to a naive scan. Once discovered it sorts as
top-level, and the nesting rule immediately below then discards every genuine
project beneath it as a nested sub-store.

Measured before the fix:

```
projects (1):  codevira-sachin -> /Users/sachin
excluded nested: 11 real projects
plan: Claude Code  -2 old / +1 named
```

`register-all` now filters candidates through `is_invalid_project_root()`, the
same refusal `get_data_dir()` has always applied. *(Test:
`TestHomeIsNeverATopLevelProject` — fails without the change. Note the first
version of that test passed vacuously, because pytest's `tmp_path` lives under
`/private/var/folders/`, which the scanner already excludes as junk.)*

### Fixed — background work no longer crashes when no project is resolvable

An unpinned server binds per tool call. Claude Desktop registers one dynamic
entry (`args: []`, no `cwd`), so the process starts at `/` — and startup tasks
and timer work run *before* any tool call, when `get_data_dir()` correctly
refuses `/`.

Two entry points let that refusal escape as a crash:

- **Log retention** wrote it to the crash log on every start. **39 of 45
  entries** on the maintainer's machine were this one line, daily for three
  weeks, while nothing was actually wrong.
- **The background watcher's incremental pass** raised on a timer, inside a
  thread, with no caller to catch it.

Both now degrade to a no-op that states the reason. The line this draws, and
the reason it is not applied everywhere: **background work degrades; a tool
answering a question refuses loudly.** A tool that returned an empty result
instead is what produced a wrong-project session brief that read as plausible
and said nothing — the call succeeded, and nothing indicated it had read a
different project's store.

A crash log that is mostly expected noise is a crash log nobody reads.

*(Tests: `tests/test_background_degrades.py` — a registry of every background
entry point, parametrised, plus a meta-test that fails when a new crash-logged
startup task appears in `server.py` without coverage. Reverting any one guard
turns it red.)*

### Added — `codevira reconcile`

`cluster_store()` and `pick_canonical()` shipped in 4.1.0 complete, tested,
and called by nothing: no MCP tool, no CLI subcommand, 294 lines a user could
not reach. The 4.1.0 notes had to say so. This is the surface.

**Report-only by construction.** `cluster_store` returns a *plan*; executing
it means rewriting `decisions.jsonl` with supersessions and alias rewrites —
separate work, on the most precious data in the product. A command that can
only read cannot corrupt anything, and knowing you have N duplicate clusters
and M conflicts is useful on its own.

Conflicts are never offered as merges. A pair where one side negates the other
scores as a near-perfect textual duplicate (Jaccard 0.83), which is exactly
why merging on similarity alone is dangerous.

Also fixed here: a decision that **cites** another (`[[D0001]]`) is no longer
read as contradicting it, and the citation match is word-bounded, so `D1`
cannot match inside `D1000`.

*(Tests: `tests/test_cli_reconcile.py` — one asserts the store is
byte-identical after a run; another asserts no conflicting id ever appears in
a merge plan.)*

### Added — enforce locked decisions over a commit range, for CI

`decision_lock` blocks a *local* commit through the pre-commit hook. For a
team that is advisory: `git commit --no-verify` overrides it, and a teammate
who never ran `codevira init` has no hook at all. CI is where enforcement
stops being optional.

A pull request has no staged index, so the existing entry point could not
evaluate one. Only two functions were index-bound — `staged_files()` reading
`git diff --cached` and `_versions()` reading `git show :<file>`. Both now
take optional `base`/`head`; the index stays the default, and a test pins that
local pre-commit behaviour is unchanged.

### Fixed — shared mode merges cleanly

Dogfooding team mode for the first time, two branches each recording one
decision: the canonical log merged correctly — the merge driver re-minted the
colliding id, both decisions survived, ids stayed unique — but `git merge`
still exited 1, because `.codevira/digest.jsonl` and `.codevira/manifest.yaml`
conflicted. Both are pure functions of `decisions.jsonl`. Committing them
makes every concurrent write in a team repo a merge conflict in generated
content nobody reviews; they are now ignored.

`AGENTS.md` is deliberately **not** ignored — it is the contract Codex and
Copilot read *without* running codevira, so dropping it would trade a
cross-tool promise for a merge conflict. Its codevira block is regenerated on
merge instead. The driver auto-resolves only when both sides agree outside the
markers: prose a human wrote is not codevira's to adjudicate, and a real
disagreement still raises a real conflict.

### Fixed — release gates that could not run reported that they passed

Three defects in the release machinery itself, all the same shape as the bugs
above, and all of which had let releases through:

- **G4 was dead.** It ran `codevira report | grep -c CRASH`. `report` is not a
  subcommand — it exits 2 with a usage error, `2>/dev/null` swallowed that,
  grep counted an empty stream, and the count was always 0. G4 **could not
  fail**. It reported "no crashes" for 4.1.0 with three CRASH entries in the
  log, and every `G4_crash_log_clean` in every past evidence file was
  meaningless. It now reads the log file directly and distinguishes clean from
  could-not-check.
- **`"skipped"` counted as a pass** in the publish hook. G3 read `"skipped"` in
  every evidence file from 2.0.0 through 3.0.0 — the real-IDE smoke script was
  a stub — and all six of those releases were allowed through. The gauntlet
  printed "NOT a release-ready state" beside it each time.
- **The hook checked five gates by name.** G1.5, G1.6, G1.7 and G2.5 were added
  to the gauntlet in 2.1.2 and never added to the hook, so seven releases went
  out with the wall enforcing a subset of itself.

The hook now enumerates every gate in the evidence file and requires `true` —
including gates it has no built-in knowledge of, which is what stops the third
from recurring. One tolerated exception, stated in place: `G4 = "warn"`,
because a crash log records history and the release may be what fixes it. The
CHANGELOG staleness gate also moved from an mtime heuristic to a git one,
after mtimes produced a false blocker on two consecutive releases.

### Fixed — docs told you to run subcommands the CLI would reject (G1.8)

`docs/alpha-tester-invites.md` asked alpha testers to collect crash logs with
`codevira report`. That command was cut in v2.2.0 and exits 2 with `invalid
choice`. The same rot had just been found in the G4 release gate above, which
ran that identical dead command — so the failure was reaching testers and the
release process from the same source.

Eight sites, not one. `codevira insights` sat two lines above the first one
and nobody had noticed. `codevira budget`, `codevira register` and
`codevira archive-legacy` appeared in live "run this" fences —
`archive-legacy` has no implementation anywhere in the tree and no successor.
`DOGFOOD.md` walked the reader through two whole scenarios for heroes cut in
the 2026-05-22 audit, one of which told them to **file a bug** if the output
came back empty. The module docstrings in `cli.py` and `cli_init.py`
advertised the dead commands too, so the rot was in the source, not only the
prose.

**New gate — G1.8**, wired into the gauntlet after G1.7: every `codevira
<cmd>` a live doc tells you to RUN must exist in the argparse dispatch table.
Source of truth is subparser **choices**, not `--help` output — choices are
what `main()` dispatches on, and they include subcommands deliberately hidden
from help (`reconcile`, `merge-driver-agents`). Checking `--help` would fail
a doc for correctly documenting a working command.

Because the bug it prevents was a gate that *could not fail*, G1.8 carries
vacuity guards of its own: it asserts the doc set is non-empty, that it
matches a meaningful number of instructions, that a planted dead command IS
caught, and that a real one is NOT.

It separates prose from instruction in three tiers (line marker, a
removal-declaring heading, or an explicit `<!-- codevira-lint: historical -->`
escape). That distinction is load-bearing: `MIGRATING.md:856` tells you to run
`codevira register` and is **correct**, because that recipe reinstalls 1.8.0,
where `register` exists. A flat check would have demanded breaking working
instructions to satisfy the linter.

Also corrected in `DOGFOOD.md`: a baseline check asserting "2170 passed, 1
skipped" — a number that drifts every week — became "0 failed"; and "the
engine's 8 active policies" is 7, measured by calling
`register_default_policies()` rather than counting the registration tuple,
which is filtered on `enabled_by_default`.

### Internal — tests that pin the shapes above

- The write path and the shared classifier are now asserted to **agree**. 4.1.0
  was cut for the negation bug and shipped without fixing it: the guard landed
  in `reconcile.classify()`, while `record_decision` goes through
  `check_conflict`, which re-implements the rule inline. Both paths passed
  their own example-based tests; nobody asserted they matched. A differential
  sweep now runs every retrieved pair through both.
- `ruff` is pinned identically in `pyproject.toml` and `.pre-commit-config.yaml`
  (0.15.14) and uses the non-deprecated `ruff-check` hook id. A range in one
  file and an exact pin in the other had the two disagreeing by nine minor
  versions, which reformatted 107 files spuriously.

## [4.1.0] — 2026-08-16

**If you are on 4.0.1, upgrade.** That release will silently replace a decision
with its own negation: supersede-on-write is on by default and fires at Jaccard
≥ 0.75, while `"never do X"` and `"do X"` score **0.75–0.83** against each other.
Measured on the shipped 4.0.1 artifact, not inferred. Only `do_not_revert`
decisions were exempt. The guard that fixes it is below, and it is the reason
this release exists.

Also here: a workspace root that is a *subdirectory* of your project no longer
binds to the wrong project, and `get_session_context` now ranks the brief by
recency × outcome-confidence instead of write order — the one change in this
release that alters observable output of a documented tool, and so the reason
this is a minor rather than a patch.

`reconcile.cluster_store()` and `reconcile.pick_canonical()` (Phases 25 and 29)
land as **library internals**. They are complete and tested, but nothing calls
them yet — no MCP tool, no CLI subcommand. They are groundwork for a merge
surface, listed here for contributors, not as capabilities you can invoke.

### Fixed — a workspace root inside a project no longer binds to the wrong project

An MCP client advertises its workspace roots, and codevira uses them to bind to
the right project when the server is not pinned. Measured against Claude Code
2.1.221: `roots/list` returns the **literal session directory**, so opening
`~/repo/packages/web` advertises that path — not `~/repo`.

Such a root has neither `.codevira/` nor `.git/`, so it matched no branch of
`pick_project_root`, fell through to "first valid root", and `choose_binding`
then kept the inherited cwd. The binding silently landed on whatever project
the process happened to start in — precisely the failure roots-binding exists
to prevent.

Each candidate root is now resolved to its **enclosing** initialized codevira
project before being classified, and duplicates are dropped — so `--add-dir`
of two subdirectories of one repo is one project, not an ambiguous multi-root
workspace.

This closes the same split already documented in `_is_git_repo`: `paths.
_discover_project_root` has always walked upward, while `pick_project_root`
judged each root as-is. Two layers disagreeing about what counts as a project.

Deliberately the `.codevira` walk **only**, not the generic marker walk — a
walk that stopped at a bare `.git` would let `choose_binding` rule 2 auto-init
`.codevira` at a monorepo root the user never opted into. The `$HOME` refusal
is load-bearing rather than defensive: `~/.codevira` always exists, so an
unguarded walk would bind every marker-less folder to `$HOME` (the v1.8.0
rogue-`$HOME`-project crash).

Proved end-to-end over the real MCP wire, not only in unit tests: with roots
pointing at `…/packages/web/src` and cwd set to a *different* project, the
patched server binds to the enclosing project while the unpatched build binds
to cwd. *(Tests: `TestSubdirectoryRoots` (6) — 4 fail without the change; 2
are regression guards for the `$HOME` and bare-`.git` limits.)*

### Added — `get_session_context` ranks by recency × outcome-confidence (Phase 26)

`recent_decisions` was a binary filter: drop reverted and outdated, then take
whatever the store returned first. That made the catch-me-up brief a function
of **write order** — a decision recorded months ago and never confirmed could
outrank one the git outcome-tracker watched survive last week.

Survivors are now ranked. Every signal is already on the row, so this costs no
extra I/O:

| signal | weight |
|---|---|
| `outcome="kept"` — the tracker watched the file survive | 1.0 |
| `outcome` unset — nothing has tested it | 0.7 |
| `outcome="modified"` — the file changed underneath it | 0.4 |
| `dnr_soft_expired` — a lock nobody re-confirmed | × 0.5 |
| recency | exponential, 90-day half-life |

Ranking replaces the *ordering*, not the filter: reverted and outdated
decisions are still hidden entirely.

### Added — the same ranking now reaches `search` and prompt injection

Phase 26 names **three** read surfaces. Only the session brief got the ranking
at first; `search` and the relevance-injection hook still ordered purely by
keyword relevance, so a two-year-old decision the tracker never validated
outranked a current one scoring a hair lower on BM25.

The arithmetic now lives once, in `retrieval.score.freshness()` —
`outcome_weight × recency_decay`, both of which already existed there while
three separate copies of the same table sat in `learning.py`, `digest.py` and
`score.py`. `now` is a **required** keyword argument, unlike `recency_decay`
which defaults it: one instant must cover a whole comparison, and having no
default makes the sample-per-row bug unrepresentable rather than discouraged.

**`search`** re-ranks by `rank_norm × freshness` and reports `freshness` in
`score_breakdown`, so an order the reader cannot explain stays impossible. The
`limit` cap moved *after* ranking — it used to sit inside the BM25 loop, so
freshness could only reorder rows relevance had already selected. `score` is
still raw BM25; its meaning is unchanged for callers.

**The injection hook** could not do this at all before: it scores digest rows,
and the digest carried no timestamp from any source (the manifest holds bare id
lists). `digest_record` now carries `ts` and the raw `outcome` label. `weight`
alone could not serve — it is a pre-applied, lossy derivative that collapses
"no outcome" and "unrecognised outcome" onto 0.5 and cannot be re-tabled by a
caller needing different weights.

One deliberate divergence, stated rather than smoothed away: the brief scores
`modified` **below** an untested decision, search scores it **above**. In a
catch-up brief churn is the liability that earns `needs_review`; in a search it
means you asked about this area and someone touched it recently. Same
arithmetic, two named tables, both in `retrieval/score.py` with the reasoning.

> **Existing projects:** the digest is appended incrementally, so decisions
> recorded before this release keep their old rows until something rebuilds
> them. Those rows fall back to the previous behaviour *exactly* — not to a
> neutral score, which would have halved them and pushed real matches under the
> injection threshold. Run `codevira sync` to rebuild immediately; otherwise it
> heals as the outcome tracker rewrites the digest.

### Added — a churn nudge on decisions whose file moved

`outcome="modified"` is exactly the churn signal Phase 26 asks for — the
tracker saw the decision's file change but not disappear. Those rows now carry
`needs_review` and a hint to `reaffirm_decision` if the decision still holds,
or `supersede_decision` / `mark_decision_outdated` if it does not. It needs a
human verdict, not
silent removal. The keys are absent on every other row, so the brief stays
lean.

### Fixed — the ranking clock is sampled once, not per row

Caught by a tie test while building the above, and worth recording because the
bug is invisible by inspection: the rank key read `datetime.now()` **inside**
the sort, so rows evaluated later came out microseconds younger. The score was
a function of evaluation order rather than of the data, and the sort quietly
preserved whatever order it was given. `_age_days` now takes the reference
instant, and any caller ranking a collection must pass one. Unpinning it turns
the tie test red on 5 runs out of 5.

### Fixed — a decision and its negation were classified as duplicates

`"never switch the package manager away from pnpm"` and the same sentence
without `never` differ by one token, so pure set math scores them **Jaccard
0.83** — comfortably over the 0.60 duplicate threshold.

That is the worst false positive available in this codebase. The classifier is
shared: Tier-1 would have aliased one meaning away, and **supersede-on-write
would have retired `"never do X"` as a duplicate of `"do X"`**. A protected
decision is guarded there, but an unprotected one was not.

A negation present on one side and absent on the other is now a **conflict by
construction**, whatever the similarity says. It stays fully deterministic — a
set difference against a fixed word list, no model. The guard keys on
*disagreement*, so two decisions that both say `never` are still duplicates.

### Added — Tier-1 store clustering: `reconcile.cluster_store()` (Phase 25)

Tier-0 (`id_repair`) resolves records that collide on an **id**. Tier-1
resolves records that say the same **thing** in different words — two engineers
recording the same decision independently, each with its own id.

Returns `{merges, conflicts, scanned, truncated}`. Duplicate grouping is
transitive via union-find, so A~C and B~C land in one cluster even when A and B
alone would not classify as duplicates — otherwise the same decision survives
twice under two canonical ids. Ordering is total before any pairing, so two
engineers running it over the same store get the same plan.

Conflicts come back as **data, never a silent pick**: the structural tier is
authoritative and this one is assistive. The phase specified routing
escalations through `consensus_store`, which was removed in 4.0 — returning
them keeps this layer free of I/O and lets the caller choose the surface.

The O(n²) scan is bounded at 2,000 records and the bound is **reported**
(`truncated`) rather than silently applied.

### Added — `reconcile.pick_canonical()`: the deterministic merge winner (Phase 29)

The reconcile core could classify a pair as duplicate / conflict / distinct,
but nothing decided **which record survives** a duplicate cluster. That pick is
what both the cross-engineer Tier-1 reconcile (Phase 25) and any future
merge surface consume, so it belongs in the shared core rather than in either
caller, where it would drift.

Returns the canonical record, the union of `tags` and `origin` provenance
across the cluster, and an **alias map** `old_id → canonical_id` so `[[Dxxxx]]`
references still resolve after a merge.

The winner order is total, and every component is a pure function of the
record:

1. **protected first** — merging a `do_not_revert` record into an unprotected
   one would silently drop the protection, so a lock outranks a plain decision
   regardless of age;
2. **earliest `ts`** — the oldest id is the one other decisions are most likely
   to reference, so keeping it minimises alias churn;
3. **writer id**, then **content hash**, then **id** — the components that keep
   the order strict once the first two collide.

Two or more *protected* members disagreeing on text sets `ambiguous`. That is a
real conflict, not a duplicate: the pick stays reproducible, but the caller
must escalate rather than merge. The committed text is always one of the
inputs — an LLM may suggest a merged wording upstream, but committing
synthesised text would make the result a function of sampling instead of
content, and convergence would be gone.

The id tiebreak is load-bearing, not belt-and-braces. Without it, records
differing only by id hash identically, tie on every component, and `sorted`
falls back to input position — the same defect fixed in `id_repair` this
release. A permutation test over the full cluster caught it here *before* it
shipped; the older order test could not have, because its two entries had
different similarities so nothing was ever contested. That test now uses
identical texts. *(Tests: `TestPickCanonical` (7), rewritten
`test_deterministic_order_independent`.)*


## [4.0.1] — 2026-08-12

Repairs team-shared memory (`init --shared` never actually worked), removes the
deprecated `codevira clean` command (a footgun — see below), and lands two
`doctor` / project-inventory fixes. Existing memory, decision data and MCP
bindings are unchanged.

### Fixed — the code graph had no import edges unless your code lived in `src/`

`get_impact` returned nothing. Not "no callers found" — *structurally* nothing,
for any project not laid out as `src/`. On codevira's own repo the graph held
**1,197 nodes and 0 edges**, and had done since at least 1 August.

Import resolution decides "is this import project-local?" by checking whether it
starts with a known project package, and that set came from `watched_dirs` in
`config.yaml` — with a hardcoded `["src"]` fallback when the key is absent. It is
absent in the common case: the legacy `init` scaffold writes `watched_dirs` into
`<data_dir>/config.yaml`, the v2.2 scaffold writes `<project>/.codevira/config.yaml`
**without** it, and creating that second file is precisely what flips
`get_data_dir()` to the in-repo path — so the config that wins is the one missing
the key. Every import then failed the gate, no edge was ever written, and
`get_impact` — the tool `CLAUDE.md` instructs every agent to call before editing —
answered "blast radius 0" for everything.

The package set is now the configured `watched_dirs` **unioned with** the
directories that actually look importable on disk. A union, not a replacement: it
can only add correct edges, so no existing project's graph can shrink on upgrade.
`node_modules`, `.venv`, `build` and friends are excluded, and resolution still
requires the target file to exist, so `import os` does not become an edge.

Measured on this repo after the fix: **793 import edges**, and
`get_impact("mcp_server/paths.py")` reports a blast radius of 186 where it
previously reported 0.

**No action needed on upgrade.** A graph already on disk stays edgeless until
something rebuilds it, and a fix that depends on reading a release note is a fix
most people never get — so a startup migration (`v401_rebuild_import_edges`)
rebuilds it for you, in the background, the first time the server starts. It is
deliberately narrow: it fires only when a graph has nodes but *no* import edges —
exactly the broken shape — so a healthy graph, an empty one, and a genuinely
edgeless single-file repo all no-op and pay nothing. It runs on a daemon thread
and is failure-isolated, so it can never delay or break startup. `codevira index
--full` still forces it by hand. *(Tests: `TestProjectPackagesFromDisk`,
`TestV401RebuildImportEdges`.)*

### Fixed — an installed IDE with an empty config file was invisible to `setup`

`codevira setup` detected an IDE only if its config file **parsed as JSON** — and an
empty file does not. Antigravity ships a 0-byte
`~/.gemini/config/mcp_config.json` until the first server is added, so on a real
machine plain `codevira setup` reported *"Detected: Claude Code, Claude Desktop,
OpenAI Codex"* and **silently skipped an installed Antigravity**. Nothing said why;
the only way in was the non-obvious `setup --ide antigravity --force`.

An app that created its own config file has already proven it is installed, even
while that file is empty. Detection now treats a present-but-empty config as
*installed, not yet configured*. Claude Desktop shared the same predicate and is
fixed with it.

The deliberate v3.0.0 refusal for a config whose contents are **non-empty but
unparseable** is unchanged — that is indistinguishable from an unrelated file at
the same path — but it no longer passes silently: it now logs what it found, the
path, and the `--force` escape hatch. *(Tests:
`test_antigravity_detected_via_EMPTY_config`,
`test_claude_desktop_detected_via_EMPTY_config`,
`test_empty_is_detected_but_corrupt_is_still_refused`.)*

### Fixed — `codevira init --shared` gitignored the memory it promised to share

`--shared` is the team path: it should keep `<repo>/.codevira/` git-**tracked** so
teammates receive the decision log. It did the opposite. A single `init --shared`
printed, in order: *"Adding `.codevira/` to .gitignore ... done"*, then its own
warning that this *"defeats codevira's core promise"*, then *"✓ Team mode —
`.codevira/` memory stays committed"*, then told you to run `git add .codevira/` —
which silently staged nothing. No teammate ever received the memory.

The cause was a seam: the legacy `init` scaffold owns the `.gitignore` entry, runs
before the scaffold that handles `--shared`, and took no arguments — so it never
learned this was a team init and wrote the very line that broke it. It now
receives the flag and, in shared mode, **removes** the entry (repairing one an
earlier default `init` or a hand edit wrote) instead of adding it. The "Team mode"
banner is now conditional and can never claim success while `.codevira/` is still
ignored. The four `.gitignore` match forms live in one shared definition rather
than a copy per call site.

**Default (non-shared) behaviour is unchanged** — `.codevira/` stays gitignored,
so per-machine memory and the anti-bleed guarantee are untouched.

The existing tests missed this because they called the inner scaffold directly and
bypassed the legacy one; the new regression tests drive the real
`python -m mcp_server` entry point. *(Tests: `test_init_shared_leaves_memory_git_trackable`,
`test_init_default_still_ignores_memory`,
`test_init_shared_repairs_an_ignore_written_by_an_earlier_default_init`.)*

### Removed — `codevira clean` (breaking)

`clean` read as tidy-up but was a full **uninstall** — it wiped `~/.codevira/`
(project data dirs, `global.db`, snapshots, `device_id`), stripped codevira from
every IDE config, and removed the launchd service. It cost a real installation
when an agent ran `yes | codevira clean` believing it pruned the registry
(D00012X — "the name is the trap"). Its two jobs are now cleanly split:

- **`codevira prune`** — tidy stale / ghost / orphan data dirs (safe; never
  touches decisions, IDE configs, or hooks).
- **`codevira uninstall`** — remove everything.

`codevira clean` now errors with `invalid choice: 'clean'`; any script calling
it must switch to `prune` (tidy) or `uninstall` (remove). The internal
full-uninstall code path is guarded so it can never run again. *(Regression
test: `test_clean_command_removed`.)*

### Fixed — `codevira doctor` recommended the *uninstaller* to tidy stale dirs

`doctor` printed *"N stale dir(s) — empty leftovers; `codevira clean` tidies
them"*, but `clean` is the deprecated full **uninstaller** — following the hint
would wipe `~/.codevira/`, every IDE config and the launchd service. The hint
now names `codevira prune` / `prune --ghosts`. It also counted *every* stale
dir while `prune` only removes those ≤ 10 KB, so the number disagreed with what
`prune` would actually remove (8 vs 0 on a real machine). Both now read one
shared `empty_stale_dirs()` predicate, so the count and the recommended command
always match. *(Regression test: `TestStaleHintPointsAtPrune`.)*

### Fixed — fix-history-only data dirs shown as removable leftovers

A data dir written by a fix-history scan holds only `graph`/`fixes.db` — no
`metadata.json` or `git_remote`, the two keys the inventory used to join a disk
dir to its `global.db` row. So a registered project with such a dir split into a
phantom *tracked* row plus a false *stale* row, and `doctor` / `projects`
surfaced real fix-history as an empty leftover. A third join key (dir name ==
sanitized project path) now resolves these to their registration — classified
`tracked`, never removable. On the maintainer's machine: stale **8 → 1**,
entries **21 → 14**, nothing newly removable. *(Regression test:
`TestSlugJoinFallback`.)*

### Fixed — the cross-engineer id repair could diverge between two machines

`id_repair.normalize()` is the deterministic floor under team-shared memory:
when two engineers each append a decision that happens to mint the same id,
it picks a winner by a total order **every machine computes identically**, so
both checkouts end up byte-identical. The module's own contract promised
*"the final content hash guarantees a strict order even when ts and writer
collide."* It did not.

`_content_hash` deliberately **excludes** the amendment field — that
exclusion is what makes `normalize` idempotent. But the winner order used
that same hash as its last tiebreaker. Two *base* records differing only in a
present-but-falsy `_amendment_to_id` (`""` or `None` — both falsy, so both
are bases) hashed identically and tied on every component. `sorted` is
stable, so the tie fell through to **input order**: two machines merging the
same records in different orders produced different files. Exactly the
divergence this layer exists to prevent.

The order key gains a fourth component, `_tiebreak_hash`, which hashes
everything except the id itself — putting the amendment field back and making
the order genuinely total. Idempotency is untouched, because this hash never
mints an id (`_mint_loser_id` still goes through `_content_hash`), and
re-normalizing only changes the id, which it excludes.

`ORDER_VERSION` is **2 → 3**, per the module's own rule that winner-selection
changes must be surfaced rather than silently disagreed over. Only inputs
that were previously *tied* can change winner; every other input sorts
exactly as before.

**Latent, not live** — no writer in the codebase emits a falsy-but-present
amendment pointer, so no existing store is affected. It was one hand-edited
JSONL or one future writer away.

Found by writing the randomized property test Phase 25's done-when always
asked for, which is now in the suite: the hand-written fixtures gave every
record a distinct `ts`, so the tiebreaker was never exercised. Verified over
3,000 generated collision fixtures — 0 idempotency failures, 0
order-dependence failures. *(Regression tests: `TestOrderKeyIsTotal`.)*

### Fixed — a failed index write could make a decision permanently unsearchable

`record()` appends to `decisions.jsonl` first and updates the FTS5 index
after, deliberately: the index update is best-effort and must never fail the
write. So a failing index write was logged and swallowed — correct as far as
it went, because the decision itself is already durable.

Recovery was the hole. `staleness_check` compares mtimes with a **1-second
epsilon**, for filesystems that only carry second-precision timestamps. A
decision appended within that second of the last rebuild, whose index write
then failed, left an index that reported itself **fresh** — so no rebuild
fired and the row never appeared. Search simply did not have it. If nothing
else was recorded for a while, that decision stayed invisible indefinitely,
and the only symptom was one `WARNING` in a log nobody reads.

Both write paths (`record`, `record_many`) now flag the index on failure via
the new `fts5_index.mark_stale()`, which drops the `source_mtime` row so
`staleness_check` takes its "never indexed" branch and rebuilds
unconditionally on the next search. Clearing the memoised freshness verdict
alone is **not** enough — the epsilon still hides the gap — and the
regression test fails against that weaker fix.

Behaviour is otherwise unchanged: the write still never fails, and a healthy
index still skips the rebuild. *(Regression tests:
`TestFtsWriteFailureIsRecoverable`, one per write path.)*

### Fixed — a record with an empty amendment pointer could have its id re-issued

`_compute_next_id_locked` mints the next id as `max(id) + 1`, skipping
amendment records because an amendment re-uses an id borrowed from an earlier
record. It decided that with `_amendment_to_id is not None`. `id_repair`
decides the same question by **truthiness**, and the two disagreed on a
present-but-empty pointer.

A record carrying `_amendment_to_id: ""` borrows nothing — there is no earlier
record to borrow from — so it is a base that owns its id. jsonl_store skipped
it anyway, dropping a live id out of the max, and the very next mint re-issued
it. That is the exact failure the function's own docstring exists to prevent:
*"`last id + 1` re-issued an id that already existed earlier in the file,
silently clobbering that record (incl. `do_not_revert` decisions)."*
Reproduced: with one such record holding `D000001`, the next mint returned
`D000001`.

It also created work for the layer below — two bases sharing an id is exactly
the collision `id_repair.normalize()` then has to repair, so the writer was
manufacturing the problem the repair pass cleans up.

jsonl_store now tests truthiness, matching `id_repair`. The two modules are
deliberately kept apart — `id_repair` imports almost nothing, and that purity
is load-bearing for its convergence proof — so the agreement is pinned by a
test that reads each module's classification from **behaviour** rather than
re-implementing either rule.

**Latent, not live**: no writer in the codebase emits a falsy-but-present
pointer. One hand-edited JSONL away. *(Regression tests:
`TestAmendmentPredicateAgreesWithIdRepair`.)*

### Fixed — routine file churn was being written to the crash log

A file that vanishes between the directory walk and the hash is ordinary on
any project with a build directory — Next.js `.next/standalone`, webpack
chunks, temp fixtures. `_get_changed_files` already handled it correctly
(catch, skip, continue), but routed the event to `safe_log_crash`.

So a normal working day wrote dozens of entries into
`~/.codevira/logs/crashes.log`. Two real costs: the **G4 release gate is
"crash log clean"**, which no project with a build directory could ever pass —
a gate that cannot pass is not a gate — and a genuine crash landed in a file
already full of non-crashes, which is where real faults go to hide. Measured
here before the fix: **51 entries, none of them actual crashes** (9 vanished
build artifacts, 6 a transient mid-upgrade `tree_sitter` import, the rest
their tracebacks).

The vanished-file case now logs at debug. Everything else still goes to the
crash log — the demotion is deliberately narrow, and a test proves an
unexpected hash failure is still recorded. *(Regression tests:
`TestTransientFilesAreNotCrashes`.)*

### Fixed — Cursor and per-project Claude Code could still bind to the wrong project

D000126 — *"a session in agent-mcp wrote its decisions into Agentic/LH"* — was
fixed for Claude Code's user-scope entry, Claude Desktop and Antigravity by
pinning each registration with `--project-dir`. Two writers were missed:
`_inject_cursor` and `_inject_claude` (the project-local `<project>/.mcp.json`)
both registered with `args: []` plus a `cwd`.

`cwd` is the **bottom** of `paths._resolve_project_root`'s chain, and that
placement is what makes it unsafe. `server._bind_project_from_client_roots`
returns early on an explicit pin — *"Respect an explicit pin — never override
`--project-dir` / the env var"* — so for every pinned IDE the MCP roots
handshake never runs at all. For these two it did, and `choose_binding` rule 1
re-binds to the client's workspace root whenever **that** root is itself a
codevira project, without consulting cwd.

So: Cursor configured for project A, opened on a workspace rooted at project B
(a monorepo parent, a multi-root workspace, or Cursor simply opened a level
up), silently writes A's decisions into B's store. `choose_binding`'s own
docstring already named the remedy — *"pin `--project-dir` for that case"* —
and these were the two registrations that never got it.

Both now emit `args: ["--project-dir", "<project>"]`, matching Desktop and
Antigravity. Existing configs are rewritten on the next `codevira setup`.
`~/.cursor/mcp.json` (true global mode, one entry for every project) still
binds dynamically — it has no single project to pin to, by design.

*(Regression tests: `TestCursorIsProjectDirPinned`. Two older tests asserted
`entry["cwd"]`; they now assert the pin, since that is the property that
actually protects the binding.)*

### Fixed — the watcher and a background full-index could rebuild the graph at once

The module lock documents itself as preventing *"the background watcher and
the background full-index from rebuilding the index simultaneously — **both**
operations must acquire this lock before touching the on-disk index."* Only
one ever did. `start_background_full_index` took it; the watcher's reindex
path explicitly did not, its acquisition having sat inside a branch dead since
v2.2.0.

A mutex held by one of two parties is not a mutex. Both write the same
`graph.db`, and `cmd_full_rebuild(full=True)` **clears the graph before
rebuilding** — so a node the watcher had just added could vanish mid-rebuild,
and both writers can collide on SQLite's own lock.

**This release made it more reachable, not less**: the new v4.0.1 import-edge
migration calls `start_background_full_index()` on a daemon thread at server
start, which is exactly when a watcher is likely to be live.

The watcher now acquires the lock too, via a module-level
`_locked_incremental()` — blocking on purpose, since skipping would drop the
file change outright, and the debounce timer means at most one reindex can
queue behind it.

Renamed `_chroma_write_lock` → `_index_write_lock`. The ChromaDB writes it was
named for were deleted in v2.2.0; the name outlived them by four minor
versions and its own comment had to apologise for it — the same
misleading-name trap as `codevira clean` and `indexer/chunker.py`, both fixed
in this release. *(Regression tests:
`TestWatcherAndFullIndexAreMutuallyExclusive`.)*

### Fixed — `index --verbose` emitted nothing at all

`codevira index --verbose` advertises *"Emit per-file decisions (matched,
skipped + reason). Use to diagnose silent 0-chunks."* It emitted nothing. The
prints lived inside the chunk/embed block gated on `_check_search_deps()`,
constant-`False` since v2.2.0 — so the flag had been inert for four minor
versions, and **this release's own dead-code removal deleted that block**,
making it permanent.

It is a *diagnostic* flag. You reach for it precisely when the index came
back empty and you need to know why — and it told you nothing, so a
misconfigured `watched_dirs` looked identical to a working one.

Re-implemented against the graph walker, which is the only place that knows
why a file was passed over. Each file now reports as indexed, or skipped with
its reason: unsupported extension, parser returned no node, already in the
graph, or unreadable.

Excluded directories are **counted, not listed**. Measured on this repo,
listing them per-file produced 31,354 lines — 30,802 of them `.venv` and
`.git` — burying the 552 that matter. They now collapse to one line each
(`30,151 file(s) excluded directory: .venv`), which is still the answer to
"where did my files go" at 568 lines instead of 31k.

Costs nothing when unused: the walker only records decisions when asked, and
`quiet` still wins so a background rebuild can never write into a live stdio
JSON-RPC stream. *(Regression tests: `TestVerboseFileDecisions` (4),
`TestVerboseActuallyPrints` (3).)*

### Added — `do_not_revert` soft-expire is finally surfaced

v3.2.0 shipped `compute_dnr_soft_expire()` and three docstrings stating the
result was *"surfaced on search/list output"*. It never was — the helper had
**zero production consumers**, so a decision locked three years ago read
exactly like one locked this morning, and `reaffirm_decision` existed to
reset a clock nothing ever showed you. One of those docstrings also named
keys the helper does not return (`dnr_age_days` vs `age_days`).

`search` and `list_all` (both the slim and `full=True` shapes) now carry:

| field | meaning |
|---|---|
| `dnr_soft_expired` | the lock is older than the threshold and due a look |
| `dnr_age_days` | how old, so the flag is actionable rather than binary |

Emitted **only on `do_not_revert` decisions**. `soft_expired` is
definitionally false without a lock to expire, so carrying the pair on every
row would be pure token cost on a surface that is deliberately
summary-by-default. Absent keys mean *"not protected"*, never *"not
computed"*.

Threshold is 180 days, override with `CODEVIRA_DNR_SOFT_EXPIRE_DAYS`, `0`
disables (the age still reports, for observability). **The lock never
auto-flips** — the flag is advice, and `reaffirm_decision` is how you act on
it.

Guarded by an invariant rather than a fixed wording: `dnr_soft_expired` is
advertised in a tool description **if and only if** search/list genuinely
emit it. Both directions are proven by mutation — scrubbing the description
while the field ships turns it red, and disabling the projection while the
description stands turns it red too. *(Regression tests:
`TestSoftExpireIsSurfaced` (6), `TestAdvertisedFieldsExist`.)*

### Internal — the code stranded by the v2.2.0 Chroma removal is gone (`indexer.chunker` no longer importable)

v2.2.0 dropped ChromaDB, sentence-transformers and torch, but left the code
*behind* them in the tree — reachable only through a `_check_search_deps()`
that returns a hardcoded `False`. Reachability was proven with an AST pass
before anything was deleted, and the graph output was verified byte-identical
on a temp project afterwards.

- **`indexer/chunker.py` → `indexer/imports.py`** (772 → 468 lines). Only the
  import extraction was ever wired to anything; a module named "chunker" that
  no longer chunks is the same misleading-name trap as `clean`. **If you import
  `indexer.chunker` directly you will now get an `ImportError`** — import
  `indexer.imports` instead. There is no public API on this module; nothing in
  the MCP tool surface or the CLI changes.
- **`indexer/index_codebase.py`** 1,592 → 1,166 lines.
- 2,545 lines removed across 9 files in one commit, `tests/test_chunker.py`
  replaced by `tests/test_imports.py`.

## [4.0.0] — 2026-08-05

Promotes 4.0.0b1 to final — same feature set as the beta (tenant isolation,
content-addressed records, one MCP server per project). This release adds the
Claude Code per-project binding fixes below, plus the test-suite and stdio
hardening that landed during the beta. No product code changed between the
final real-machine verification of 4.0.0b1 and this tag beyond the fixes listed
here.

### Fixed — Claude Code per-project MCP binding (setup / uninstall / untrack)

- **`codevira setup` registers Claude Code per-project.** A bare user-scope
  entry (`args: []`, ambient cwd resolution) let the server bind to the wrong
  project — a decision recorded in one repo could surface in another
  (`get_roadmap` returning a sibling project). Setup now writes a scoped
  `codevira-<slug>` entry pinned with `--project-dir` under
  `projects[<path>].mcpServers`, and removes any pre-existing bare entry.
- **`codevira uninstall` sweeps per-project entries.** It cleaned only the
  top-level `mcpServers`, leaving the scoped `codevira-<slug>` entries that
  `setup` now writes under `projects[<path>].mcpServers`. It now sweeps both.
- **`codevira untrack <project>` sweeps per-project entries.** Same nested
  blindness; it now removes the target project's scoped Claude Code entry too,
  matched by its `--project-dir`.

### Fixed — test suite: three process-global leaks made tests order-dependent

Seven tests passed in collection order — the order CI and `make test-unit` use
— and failed under a randomized order, so no gate could see them. An eighth
and ninth passed *vacuously*. Three leaks in the test harness, not in shipped
code:

- **`tests/test_index_codebase.py` mutated the real `rich` modules.** Two
  helpers built fake `rich` sub-modules for `patch.dict(sys.modules, ...)`,
  but when the real module was already imported — always, since `rich>=13` is
  a hard dependency — they assigned `Console`/`Table`/`Panel` straight onto it.
  `patch.dict` restores the `sys.modules` *mapping*; it cannot undo an
  in-place attribute mutation on a module it never owned. Once those tests had
  run, every later test in the process rendered through a `MagicMock`:
  `cmd_status` output came back empty, or with `<MagicMock id=...>` where the
  table belonged. Replaced with one `patch.object`-based context manager, which
  unwinds. The `_restore_real_rich` fixture that partially papered over this
  (it reloaded `rich.console`, never `rich.table` / `rich.panel`) is gone.
- **`crash_logger`'s two module-level caches survived across tests.** `_logger`
  memoises a `RotatingFileHandler` bound to `<global_home>/logs/crashes.log` at
  first use, and every test gets a different fake global home — so the first
  test to record a crash kept every later `log_crash()` writing into *its* tmp
  dir. `_recent_crashes`, the 60-second duplicate-suppression window, has the
  same problem: the whole suite runs inside one window, so two tests raising
  the same placeholder exception share a signature and the later write is
  silently dropped. Both are now cleared per-test by the autouse
  `_isolate_global_home` fixture.
- **`mcp_server.server._is_http_transport` latched `True` for the session.**
  `run_http_server()` sets it and never unsets it — correct in production, one
  process serves one transport — but once `tests/test_http_server.py` had run,
  `_bind_project_from_client_roots` short-circuited for every later test. The
  two positive cases in `tests/test_binding_e2e.py` failed; the two negative
  cases ("must NOT bind") passed for the wrong reason, which is the more
  dangerous half. A new autouse fixture clears it, and `_roots_bind_attempted`,
  per test.

Regression guards added for each; each fails if its fix is reverted.

### Added — a shuffled-order CI job (`make test-unit-random`)

Contributor-facing. `pytest-randomly` joins `[dev]`, and CI gains a
`test-random-order` job that runs the unit suite in a random order — the check
that would have caught all three leaks above years earlier. It is deliberately
**off by default**: the plugin auto-enables the moment it is installed, so
`addopts = ["-p", "no:randomly"]` keeps `pytest`, `make test-unit`,
`make test-e2e` and the release gauntlet in collection order, and only
`make test-unit-random` opts back in. On failure pytest-randomly prints the
seed it chose; reproduce with `--randomly-seed=<n>`.

### Fixed — a background index thread wrote to the MCP stdio transport

`start_background_full_index()` runs `cmd_full_rebuild()` on a daemon thread
inside the MCP server process, where `sys.stdout` **is** the JSON-RPC
transport. `cmd_full_rebuild` rendered its progress bars and its
`✓ Graph built: N nodes, M edges.` line to a stdout `rich` Console, so an
auto-init rebuild could inject text mid-protocol and corrupt the stream for
any stdio client.

`cmd_incremental` already took a `quiet` flag and `start_background_watcher`
already passed `quiet=True`; `cmd_full_rebuild` was the missing half of that
pair. It now accepts `quiet` (which also mutes the `rich` Progress bars — they
share the console) and the background caller passes `quiet=True`. Completion
is logged via `logger.info`, so a quiet background run stays observable.
`codevira index --full` and `codevira init` output are unchanged.

Surfaced as an order-dependent CI failure: the stray line landed in an
unrelated test's captured stdout and broke its `json.loads`.

### Fixed — `codevira search --json` could emit a non-JSON stdout

A machine-readable mode that emits nothing on failure turns a local problem
into an `Expecting value: line 1 column 1 (char 0)` several layers from the
cause. `--json` now writes exactly one JSON object on **every** exit path: a
backend exception yields `{query, count: 0, results: [], error}` with exit
code 1, a non-dict backend result is tolerated, and all human-readable
diagnostics go to stderr where they cannot pollute the document.

---

## [4.0.0b1] — 2026-08-01

> **Upgrading?** See [MIGRATING.md](MIGRATING.md). Take a snapshot first:
> `codevira memory snapshot --all-projects --note "before 4.0"`.

### Breaking

- **`global.db` gains a `tenant` column** — the one change that cannot be
  downgraded. Cross-project preferences and rules are now scoped to
  `$CODEVIRA_TENANT` (default `local`). A single-user machine sees no
  change; a shared `$HOME` (CI runner, devcontainer, server) stops
  bleeding one person's learned state into another's. The `UNIQUE`
  constraints were rebuilt to include `tenant` — without that, one tenant
  holding a signal would permanently block another from storing it. The
  migration verifies its row count and rolls back rather than completing
  a lossy rewrite.
- **15 MCP tools removed (52 → 37 defined, 36 advertised)** — the
  thirty-seventh, `refresh_graph`, is deliberately hidden from
  `tools/list` and still callable; an agent counting its own tool list
  sees 36. Each cut on measured usage across
  4,203 transcripts: the consensus (4), reflections (3), spatial (4) and
  preferences (2) subsystems, plus `get_code` / `get_signature` (zero
  calls in 2.5 months). `origin_of` is retained. The CLI subcommand
  `codevira tune-weights` is also gone. **No recorded data is deleted** —
  these were surfaces; `codevira export` still includes everything.
- **`session_log_enforcer` defaults to `block`** (was `warn`).
- **`codevira clean` now requires typing `uninstall`** and will no longer
  accept a piped `y`. If you have a script doing `yes | codevira clean`
  it will now abort — which is the point. `clean` is the full
  uninstaller: it wipes `~/.codevira/` including snapshots, strips
  codevira from every IDE config, and removes the launchd service. The
  name says tidy-up. On 2026-08-01 that gap destroyed a real
  installation on this project's own machine, so `clean` is deprecated
  in favour of `codevira uninstall`, and `codevira reset`'s typed
  confirmation (v2.1.2) now guards it too. Scripted use keeps working
  via the explicit `--yes`; the fix targets *accidental* confirmation.

### Added — a way back, and a way to enforce everywhere

- **`codevira memory snapshot | list | undo`.** `.codevira/` is
  gitignored, so `git revert` could never roll back the memory store.
  Now something can — and undo is itself undoable, because restoring
  captures the current state first. `--all-projects` covers every
  registered repo.
- **Commit-boundary enforcement.** `codevira engine install-git-hook`
  runs locked decisions against staged changes through the same engine
  the IDE hooks use, so a `do_not_revert` decision is a physical veto in
  *any* editor — they all commit with git. Merge commits are never
  blocked; `git commit --no-verify` overrides once.
- **`mcp_server/egress.py`** is now the only module permitted to import a
  network client, enforced by a CI test that walks the import graph and
  fails the build. `CODEVIRA_NO_NETWORK=1` is an absolute kill switch,
  checked before any config file. The entire network surface remains one
  advisory PyPI version check.
- **`$CODEVIRA_HOME`** relocates the global data directory — separate
  profiles, containers with a read-only `$HOME`, CI runners.
- **`codevira prune`** — the tidy-up `clean` sounded like. Removes
  project data dirs whose path no longer exists, `global.db` rows
  pointing at nothing, ghost dirs from interrupted inits, and legacy
  `.codevira.migrated/` backups. Decisions, IDE configs and hooks are
  never touched. `--dry-run` first; `--orphans` / `--ghosts` /
  `--legacy` to narrow. The safe operations used to be the ones hidden
  behind flags while the destructive one was the bare default — that is
  now inverted.

### Fixed — the sdist shipped a test suite that could not run

Left to itself, setuptools inherits distutils' legacy `test*.py` default:
non-recursive, and no match for `conftest.py`. The result was **96 of 167
test files** — the flat `tests/` directory alone, without `e2e/`,
`integration/`, `engine/` or `storage/`, and without the conftest that
sets `CODEVIRA_HOME` and prepends the repo to `PYTHONPATH`.

Missing those two lines, a packager building from the sdist would have
had the suite write into their own `~/.codevira/` and import
site-packages instead of the tree under test — the two bugs this release
fixes for us, packaged for redelivery. `MANIFEST.in` now states the
intent explicitly, including the e2e fixtures' `.md`/`.json`/`.ts`/`.yaml`
that a `*.py` rule would have shipped the tests without.

The wheel is byte-identical: this touches only the sdist.

- Contributors: the `check_real_ide_smoke.sh` gate (G3) no longer
  registers its throwaway project in your real `~/.codevira/`. It boots
  under its own `CODEVIRA_HOME`, so a killed run leaves nothing either.

### Fixed — memory that survives a two-host merge

- **A stable machine identity (`origin.device_id`).** `host_hash` derived
  from `uuid.getnode()`, which returns whichever of a laptop's many
  interfaces enumerates first — measured **4 distinct values from one
  machine over 7 weeks**, two of them live concurrently. `id_repair` keys
  amendment attribution on writer identity, so a developer whose VPN
  reconnected became a stranger to their own decision.
- **Amendments record who made them.** `mark_protected`, `reaffirm`,
  `mark_outdated`, `set_flag` and `supersede` wrote anonymous rows (0 of
  96 carried provenance), so on a two-host merge a supersession landed on
  whoever won the id race — retiring the wrong engineer's decision.
- **`id_repair` repoints decision-to-decision edges.** It renumbered
  colliding records without updating `superseded_by`, leaving dangling
  supersessions.
- **Content-addressed `uid`** on every record, plus `_amendment_to_uid`
  edges so attribution needs no heuristic. Deliberately *not* `uuid4`,
  which measurably breaks cherry-pick dedup (1 record → 2). **Nothing is
  back-filled** — a pre-4.0 record's uid derives from its content.
- **`origin` and `uid` are never overlaid onto a base record** by an
  amendment, so amending someone else's decision no longer rewrites its
  authorship.

### Changed — less surface, faster reads

- Warm-call p95 **10.18 ms → 1.92 ms** against D00012K's 3 ms ceiling.
- One ranking definition (`mcp_server/retrieval/score.py`) replaces four
  implementations on three incompatible scales.
- `symbol` is derived from the session's own edit instead of being typed
  by an agent (it sat at 1 of 123 populated).

### Added — the product explains itself (Step 2)

A refusal used to show an id, 120 truncated characters and a date. It now
carries the decision's reasoning, the alternatives that were rejected, and the
condition that would justify revisiting it — so a `do_not_revert` lock is
something a user can actually satisfy rather than a ratchet nobody dares touch.

- `record_decision` now **declares and forwards** `alternatives_considered` and
  `would_re_examine_if`. Both were accepted by every layer beneath the MCP
  surface since v3.1.x but never declared in the inputSchema, so they read
  0/1365 across every project — a dead write path, not agent laziness.
- `write_session_log` gains `task_type` + `skill_ids`. Skill induction filters
  on `task_type`; with 62/62 sessions at `None` it was structurally guaranteed
  to yield nothing regardless of usage.
- `context` now reaches every reader: `search_decisions`, the digest that feeds
  prompt injection, and the injected block itself.

### Fixed — cross-project memory bleed in the engine

Both halves of the engine resolved storage paths **ambiently** rather than from
the project the event came from. Verified live: a context built for a fresh
one-decision project returned 10 of another project's decisions including its
`do_not_revert` locks, and a `UserPromptSubmit` was injected with a different
repo's decisions.

This is the enforcement- and injection-side twin of the v3.7.1 binding bugs, and
it is the symptom that caused enforcement to be switched off on two large
projects (D00012O).

- `signals.decisions()` / `signals.search_decisions()` → scoped
- `relevance_inject` `_load_indexes` / `_fts_candidates` / `_config` → scoped
  (a project can no longer inherit another's injection budget)
- `decisions_store.list_all()` gains `project_root`; `None` preserves prior
  behaviour for every other caller

### Fixed — pre-release builds silently stopped receiving update notices

`_is_newer` applied the strict release-only parser to the **local** version, so
any `dev`/`rc`/`a`/`b`/`post`/`+local` build parsed to `None` and never
notified. `latest` stays strict — we never nag toward a pre-release.

### Added — per-verdict enforcement audit log

`decision_lock`, `anti_regression` and `blast_radius` recorded nothing, so the
false-block rate was unmeasurable. Verdicts now append to
`.codevira-cache/enforcement.jsonl` with `host_hash`, `version` and `ide`.
Cache-only, bounded, and provably unable to change a verdict.

### Removed — Windsurf is no longer a supported injection target

Windsurf was discontinued (folded into Cursor), so codevira no longer
auto-detects it or writes MCP config for it. Removed from setup detection,
the `--ide` menu, `inject_ide_config`, doctor hints, and all user-facing
docs/website. **Backward-compatible:** `origin.py` still *recognizes*
`"windsurf"` so decisions recorded by Windsurf before 4.0 read back
correctly, and `codevira uninstall` / `untrack` still clean up any existing
`.windsurf/` and `.windsurfrules` files left on disk. No migration needed —
nothing writes new Windsurf entries, and existing ones are inert.

### Changed — `session_log_enforcer` defaults to `block` (data-gated flip)

v3.3.0 shipped the enforcer in `warn` mode with instrumentation, promising to
flip the default "once that data confirms warn-mode is low-noise". The recorded
data (`.codevira-cache/enforcer_outcomes.jsonl`) now says so: **324 STOP
evaluations over 7 weeks — 218 compliant / 22 gap_warned / 84 skip_no_commits**,
a 9% warn rate on commit-bearing sessions.

A session that ships commits without calling `write_session_log` now has its
Stop refused so the AI can write the log, rather than getting a nudge it can
ignore.

- `CODEVIRA_SESSION_LOG_ENFORCER_MODE=warn` restores the previous default;
  `=off` disables the policy entirely.
- **Honest caveat:** the sample is 7 distinct sessions on one maintainer
  machine — the compliance ceiling, not a representative population. Expect a
  higher fire rate in the wild, and the escape hatch above to matter.

### Fixed — Stop-event blocks re-engage the AI instead of halting the turn

Found while flipping the enforcer default. `claude_code_hooks._emit` emitted
`{"continue": false, "stopReason": ...}` for **every** blocking verdict. On
`Stop` that ends Claude's processing and addresses the *user* — the opposite of
the documented block-mode behavior ("force the AI to retry"). Any Stop policy
that blocked would have cut the final response off.

- Stop / SubagentStop blocks now emit `{"decision": "block", "reason": ...}`,
  which refuses the stop and feeds the reason back to the AI.
- Claude Code's `stop_hook_active` flag (previously read nowhere in the
  codebase) now degrades the second consecutive block to a warn, so a policy
  the AI *cannot* satisfy — MCP unreachable, read-only store — can never loop.
- PreToolUse / UserPromptSubmit block shapes are unchanged, with a regression
  test pinning that.

### Added — `codevira register-all`: one MCP per project (heals wrong-project binding)

The shared "single `codevira` entry that auto-detects the project" model proved
fragile: a bare (project-less) entry out-ranks project-scoped ones, so a session
opened in project A could read project B's memory (the "opened LH, got UDAP"
class of bug). On non-project-aware clients (Claude Desktop, Antigravity) there
is no reliable auto-detect at all.

`codevira register-all` abandons auto-detect for the reliable model: it **zeroes
every `codevira*` MCP entry** across all detected IDEs, then registers each
discovered project as its **own uniquely-named MCP** (`codevira-<slug>`)
hard-pinned to `--project-dir`. One MCP per project — no collisions.

- **Dynamic discovery, nothing hardcoded.** Projects are the union of dirs
  already registered in an IDE config and dirs with a `.codevira/` store found
  by scanning the ancestors of those (plus any `--scan-root`). Nested monorepo
  sub-stores (e.g. `repo/packages/db/.codevira`) are excluded automatically.
- **Safe.** Every config is backed up (`*.bak-registerall-*`) before it is
  rewritten, and only `codevira*` keys are touched — all other MCP servers and
  settings are preserved. `--dry-run` shows the plan and writes nothing.
- Spans Claude Code (project-scope), Claude Desktop, and Antigravity.

### Added — `codevira doctor --fix`

`doctor` flagged a bare-global-entry binding conflict and told users to run
`codevira init`, but `init` only warned and never removed the bare entry.
`codevira doctor --fix` now applies the auto-fixer for any WARN/FAIL check that
has one (currently: remove the bare `codevira` entry that shadows project pins),
backing up `~/.claude.json` first and touching only the `codevira` key.

### Fixed — Claude Desktop setup overwrote the previous project (wrong-project bleed)

Claude Desktop is **not project-aware** — it reads one global config with no
per-window `cwd`. But `codevira setup` wrote every project under the *same* bare
`codevira` key, so setting up a second project silently overwrote the first and
Desktop pointed every project at whichever was configured last. Setup now mints a
**named per-project entry** (`codevira-<project>`) for Desktop, matching the
Antigravity path and byte-identical to what `register-all` / `doctor --fix` write
(no duplicate keys). Existing bare entries are still healed by those commands.

### Fixed — git worktrees fragmented memory (and a migration to re-unify it)

A `.git` file (not dir) meant a linked worktree looked like its own project, so
`codevira_dir()` gave each worktree a **separate** `.codevira/` — decisions made
in a worktree couldn't be merged back to the main checkout. Now a linked
worktree's memory redirects to the **main** worktree root (opt out with
`CODEVIRA_WORKTREE_ISOLATED=1`), so worktrees write straight into the shared
store — nothing to merge. Honors the write-path root validation (`D000012`): if
the derived main root is invalid, it falls back to the worktree rather than
writing memory somewhere bad.

For worktrees that already wrote their own `.codevira/` before this fix, a
startup migration folds those decisions into the main store via the same
union+dedup as the git merge driver, then renames the worktree store to
`.codevira.premerge-<ts>` — **never deleted** (honors `D00011Z`). Re-runs on
every startup, so it self-heals.

---

### Fixed — a background auto-init could report progress into a record it no longer owned

`auto_init._update_progress` re-resolved the module global `_progress` on every
write, so an init run that was still going after that global had been rebound
underneath it wrote its stale status into the *current* record. Production never
rebinds `_progress`, so runtime behaviour is unchanged — but any harness that
re-initialises module state (the test suite does, between tests) could have a
finished-with run stamp `status="indexing"` over a fresh record.

`ensure_project_initialized` now hands the thread the progress record that
exists when it launches, and `_update_progress` takes an optional
positional-only `_record`. Late writes from a superseded run land in their own
abandoned dict instead of the live one.

This surfaced as two intermittent CI failures that no amount of state-resetting
could fix, because the reset and the stale write are concurrent by construction:
`test_auto_init.py::TestGetInitProgress::test_default_state`
(`assert 'indexing' == 'not_started'`, Python 3.10 job only) and
`test_tools_graph.py::TestGetNode::test_get_node_not_indexed_returns_null_counts`
(`KeyError: 'not_indexed'`, order-independent).

### Fixed — the test suite now fails any test that leaks a background thread

Every thread codevira starts is named `codevira-*`. A new autouse fixture joins
any that are still alive at teardown and fails the test if one survives, so a
leaked thread can no longer run inside a later, unrelated test — mutating its
module state and writing to the filesystem after that test's `$HOME` and
`get_data_dir` patches have been torn down. Set
`CODEVIRA_TEST_THREAD_JOIN_TIMEOUT=0` to run it as a zero-grace audit.

### Fixed — `get_node` broke the v2.1.2 Item 2 contract during background indexing

`get_node()` has four not-found branches. Three of them (no graph DB / empty
graph / file absent from a populated graph) carried the v2.1.2 Item 2 contract:
every not-found return ships `not_indexed: True` plus `null` for
`rules_count`, `dependencies_count` and `key_functions_count`, precisely so an
agent cannot confuse "never indexed" with "indexed and genuinely has zero
dependencies".

The fourth branch did not. The v1.6 early return taken while auto-init's
background index is still running (`get_init_progress()["status"]` is
`initializing` or `indexing`) predated Item 2 and returned only
`found` / `status` / `file_path` / `message` / `hint`. An AI agent that called
`get_node` mid-index got a `KeyError` on `result["not_indexed"]`, or — reading
via `.get()` — saw the fields absent, which is the exact ambiguity Item 2 was
written to remove.

The root cause was placement, not an omission: the shared `_not_indexed_counts`
dict was defined *below* the auto-init check, so the initializing branch could
not reference it. It is now hoisted to the top of the `if not node:` block, so
one definition serves all four branches and any branch added later has the
contract in scope. `status`, `message` and `hint` are unchanged — this is
purely additive to the response.

`get_impact()` was checked for the same hole and does **not** have one: it has
no initializing early return and falls through to its three
contract-carrying branches. The regression test asserts `get_impact`'s contract
under `status="indexing"` anyway, so one cannot be introduced later.

Diagnosis in `D000138`; the code fix landed in `03c461a`, covered by
`tests/test_graph_not_indexed_contract.py` (parametrised over every
`_progress["status"]` value, because the defect was a *missing* case and a test
that only covers the known case cannot catch the next one).

---

## [3.7.1] — 2026-07-20

### Fixed — the centralization migration silently orphaned ALL memory (critical)

`migrate_to_centralized` copied `config.yaml`, `roadmap.yaml`, `graph.db` and
`codeindex/`, then renamed `.codevira/` → `.codevira.migrated/` — but it never
copied the store's memory files. Every migrated project then read as **zero
decisions** while its real history sat stranded in the renamed directory.
Observed in the wild: a project with 496 decisions showed 0 after an IDE
restart. The migration predates the JSONL memory files (added in 2.2.0) and was
never updated for them.

The root cause is that the centralized store is **write-only for memory**:
`storage/paths.py::codevira_dir()` hardcodes `<project>/.codevira` and is the
sole route for decisions, sessions, outcomes, skills, digest and manifest.
`get_data_dir()` — the centralized resolver — is consulted only for `graph.db`,
`codeindex/`, `logs/` and `config.yaml`. So the memory was copied somewhere
nothing reads, and the rename removed the copy that mattered.

- **Migration is now non-destructive.** It never moves memory and never renames
  `.codevira/`. Centralization is a *mirror* of derived/global artifacts, not a
  move of the source of truth — so nothing can be stranded, and no
  `.codevira.migrated/` is created at all.
- **Self-heal on every start.** `v371_recover_orphaned_memory` restores
  stranded memory **into the in-repo store**, checking both stranding sites,
  never clobbering a live file, and never dragging a 20M+ graph into the repo.
  It is exempt from the migration ledger so it can't be sealed shut by a run
  that found nothing to do.
- **Backups are no longer destroyed.** A second migration used to `rmtree` an
  existing `.codevira.migrated/` — which fired whenever a project directory was
  renamed (new path key) and destroyed the last copy. `cleanup_legacy_dir` (and
  therefore `codevira clean --legacy`, which described these as "harmless")
  now refuses to delete a backup holding the only copy of a memory file.
- **In-repo stores are never migrated** — `git_shared: true` or a git-tracked
  store stays put. Renaming those away broke team sharing and showed up as a
  wall of deletions that reads like data loss.

If a project was hit before upgrading and its store was git-tracked, recover it
with `git checkout -- .codevira/`; otherwise the new migration restores it
automatically on next start.

### Fixed — sessions bound to the wrong project

Several independent defects could make a session read or write **another
project's** store. All were found by an adversarial review pass.

- **A rebind only bound one tool call.** The MCP SDK starts a fresh task per
  message, and `main()` pinned the project root in the *root* context before
  `asyncio.run`, so every task inherited that pin and clearing it only affected
  the calling task. `set_project_dir()` therefore took effect once and every
  later call silently reverted — the "my LH session returns UDAP's decisions"
  symptom. A pin generation counter now invalidates inherited pins across tasks.
- **A shared git remote hijacked an initialized project.** The remote lookup ran
  before the in-repo check, so any clone, fork or second checkout could be
  routed to a sibling's store. An explicit local init now outranks a remote
  match; the remote lookup keeps its real job (finding the store after a rename).
- **A ghost directory beat a real store.** The lookup matched on `metadata.json`
  alone, so a metadata-only directory out-ranked a genuinely initialized project;
  `glob()` order also made the winner vary between runs. Candidates now require
  a real store and are chosen deterministically.
- **Git worktrees and submodules were unrecognized.** `.git` is a *file* there,
  not a directory, so binding declined and the server kept the wrong project.
- **A stale cache was never re-resolved.** The "no store yet" guess was cached
  forever, so a server already running when you ran `codevira init` kept using a
  directory the CLI never reads.

### Fixed — `repair_ids` could destroy a concurrent decision

`repair_ids` released its read lock before taking the write lock, so a decision
appended in that window was overwritten by the full-file rewrite. It runs at
**every server start**, so a user with several IDE windows open could lose a
decision recorded in one while another booted. Read, transform and rewrite now
happen under a single exclusive lock, and a clean store is left byte-identical
instead of being rewritten on every boot.

### Fixed — IDE config could be replaced wholesale

`~/.claude.json` holds your OAuth account, full project history, telemetry and
every other MCP server. A momentarily unparseable file (a concurrent write by
the IDE itself, a partial sync) was treated as "missing" and the whole file was
replaced with a one-key document. Codevira now refuses to overwrite a config it
cannot read.

### Fixed — decision memory correctness

A cluster of read-layer defects, all found by adversarial review, that made
memory wrong rather than lost.

- **Retiring a decision now retires it everywhere.** `mark_decision_outdated`
  hid a decision from search but the index regenerators and the AGENTS.md
  writer ignored `is_outdated`, so it was still injected into every prompt and
  still published to the file Cursor / Copilot / Codex / Windsurf read.
- **Amendments no longer inject as blank noise or reset timestamps.** The
  regenerators read raw lines instead of the merged view, so unprotecting a
  decision never took effect, protected decisions injected with no text, and an
  amendment overwrote the base's creation time — silently resetting the 180-day
  `do_not_revert` staleness clock. `ts` is now preserved (and a missing base
  `ts` is healed rather than nulled).
- **A decision on a path with glob characters is findable and protectable.**
  `list_decisions` treated the literal path as an `fnmatch` pattern, so a
  decision on `app/[slug]/page.tsx` (every Next.js / SvelteKit / Remix dynamic
  route) was invisible and its lock never fired.
- **`record_many` scrubs secrets** — it bypassed sanitization, so a credential
  in a bulk-imported decision could reach `decisions.jsonl`, the index and the
  committed `AGENTS.md`.
- **`supersede` no longer forks a chain.** Superseding an already-superseded
  decision is refused (and points at the current head) instead of producing two
  contradictory active decisions.
- **An orphan amendment survives a reordered file** (e.g. a git union-merge),
  the human-readable `D0000NN` id scheme survives a cross-engineer merge repair,
  and `get_session_context` now includes each decision's `id` so it can be
  expanded.

### Added — `codevira init --shared` (team-shared memory)

Two engineers on the same repo need to see each other's decisions, which
requires `.codevira/` memory to stay committed. The 3.7.1 anti-bleed change
untracked it unconditionally, which also defeated the cross-engineer merge
driver: init registered a merge driver for `decisions.jsonl` *and* untracked
that same file in one run, so the driver could never fire.

- `codevira init --shared` writes `git_shared: true`, which keeps memory
  git-tracked and makes `doctor`'s `committed_memory` check pass instead of warn.
- Default (no flag) still untracks, so cross-project bleed stays fixed for every
  project that did not opt in. The flag persists, so a plain re-init won't undo it.

### Fixed — Claude Code bound sessions to the wrong project

A **bare** global `codevira` entry (no `--project-dir`) in `~/.claude.json`
out-ranks project-scoped registrations, so a session bound to a guessed project
instead of the one you opened — surfacing as "my LH session returns UDAP's
decisions". Deleting the bare entry by hand didn't stick, because every
subsequent `init` re-added it.

- Writing a project-scoped registration now **displaces** the conflicting bare
  global entry.
- Global registration is **skipped** when project-scoped entries already exist.
- A global entry that deliberately pins `--project-dir` is left alone.
- New `doctor` check `claude_binding_conflict` reports the coexistence.

Note: Claude Desktop has a single global MCP config with no per-project scope,
so it can only ever point at one project.

### Fixed — Antigravity
- Server **degrades gracefully** ("limited mode") instead of EOF-crashing when
  launched on an invalid root — the `/ is a system directory` crash.
- Antigravity gets **per-project entries, never the bare global one**.
- **PreToolUse hard-enforcement hook**: `do_not_revert` decisions are now
  enforced in Antigravity, not just Claude Code.

### Fixed — cross-project memory bleed
- `_find_project_by_git_remote` never matches an empty/`None` remote, which had
  made every remote-less project resolve to the same store.
- `init` + a new `doctor` check stop memory travelling via git-tracked
  `.codevira/` files.

### Added
- `codevira untrack <project>` — surgical per-project un-register.

---

## [3.7.0] — 2026-07-16

### Changed — opt-in project tracking (no more silent auto-adopt)

Codevira now tracks **only projects you explicitly `codevira init`**. With a
single global MCP registration its tools are available in every IDE window — but
previously *any* project you merely opened got a data dir and started being
tracked (the graph-read path alone — e.g. `get_impact` before an edit — adopted
it, which is how `~/.codevira/projects/` filled with dirs you never chose).

- **Un-init'd projects are inert.** Read tools return an empty payload + a
  "run `codevira init`" hint; write tools refuse with the same hint; the engine
  hooks (blast-radius, prompt-capture, memory fan-out) don't fire; nothing is
  written — no `~/.codevira/projects/<key>/` dir, no `global.db` row, no
  `.codevira-cache/`.
- **Existing tracked projects keep working, zero migration.** A committed
  in-repo `.codevira/config.yaml` (or its centralized equivalent) grandfathers
  a project in. The marker travels via git, so teammates and other IDEs inherit
  the opt-in.
- **`codevira init`** is the one-time, per-project opt-in.
- **Escape hatch:** `CODEVIRA_AUTO_ADOPT=1` restores the pre-3.7 behavior (track
  every project you open); `=0` is strict (refuse without hints). Default is
  `hint`.

### Fixed
- **Decision-id drift within a process (D000118).** `get_project_root()`
  re-resolved from `cwd` on every call, so a `cwd` change between `record()`
  and `search()` in one process bound them to two different `.codevira` stores —
  each minting ids independently (non-monotonic / duplicate ids, and a
  just-recorded decision missing from search). The resolved root is now pinned
  for the request; a later drift logs a WARN but the pin wins.
- **Activity heatmap blind to some edits.** `NotebookEdit` (`notebook_path`) and
  camelCase MCP tools logged `<unknown>` instead of the file they touched; the
  edit-path resolver now covers the full key set.
- **Anti-Regression fix-history went stale on long-lived servers.** The git
  `fix:`-commit scan ran once at startup; it now self-freshens (HEAD-gated) on
  read, so `fix:` commits made after boot are seen without a restart.

### Added — memory freshness (stale decisions no longer block you)
- **`mark_decision_outdated(id, reason)`** — tombstone a decision that's simply
  no longer true so it stops surfacing in `get_session_context` /
  `search_decisions` / `list_decisions`, without deleting it (reversible via
  `set_decision_flag(is_outdated=false)`).
- **Freshness ranking on read.** `get_session_context` now hides superseded,
  outdated, and `outcome=reverted` decisions from `recent_decisions`.
- **Supersede-on-write.** `record_decision` now *supersedes* a strong,
  unprotected near-duplicate instead of appending a parallel twin (the way
  stale twins used to accumulate). Protected (`do_not_revert`) near-duplicates
  are never auto-superseded — the conflict is surfaced for you to act on.
  Opt out with `force=True` or `CODEVIRA_SUPERSEDE_ON_RECORD=0`.

### Added — cross-engineer, one repo
- **Deterministic decision-id collision repair.** When two engineers on two
  branches both mint the same id, `git merge` combines the appended lines
  cleanly and one decision used to be silently shadowed on read. New:
  - `read_merged` now WARNS on a base-id collision instead of hiding it.
  - **`codevira repair-ids [--apply] [--semantic]`** — deterministic repair:
    the earliest writer keeps the id; the loser gets a content-derived id;
    byte-identical duplicates are dropped. `--semantic` also *reports*
    near-duplicate decisions (different ids, similar text) for review — never
    auto-merged. Idempotent; converges (a fixed point, so it can't oscillate).
  - **git merge driver** (`codevira merge-driver`) registered by `codevira init`
    via `.gitattributes` + git config, so collisions resolve automatically on
    `git merge` / rebase — both engineers converge to byte-identical output.

### Added — one MCP registration for all your projects
- **Single user-scope registration by default.** `codevira init` now registers
  ONE user-scope MCP server instead of a per-project entry, so N projects no
  longer create N codevira servers in your IDE. The single server resolves the
  active project from the MCP client's workspace roots at runtime. IDEs that
  can't do project-agnostic config (Claude Desktop, Antigravity) still get a
  per-project entry. Opt back with `codevira init --per-project` or
  `CODEVIRA_INIT_PER_PROJECT=1`.
- **Per-request project-root pin.** The project-root pin is now a `ContextVar`
  — scoped per request instead of process-global, so it can't leak across
  requests. (Each IDE window already runs its own codevira process bound to its
  workspace; one process serving many projects *concurrently* also needs the
  explicit override to be per-request, which is a follow-on.)

### Added — automatic, non-breaking upgrade (self-heal, zero manual steps)
- **Startup self-heal.** `migrate.run_startup_migrations()` runs at server
  startup: version/ledger-gated (each step runs at most once), lock-protected
  (concurrent IDE processes can't race), backup-first, and failure-isolated (it
  can never block startup). Users never run a manual command after upgrading.
  - **Pre-3.7 id collisions are repaired automatically** — backup to
    `decisions.jsonl.bak-pre-v370`, then the deterministic repair, through the
    same exclusive lock + atomic replace a normal append uses (safe during
    active use — a concurrent `record_decision` is serialized, not lost).
  - **The decision-log merge driver self-installs.**
  - **A stale per-project MCP entry is removed** — but only when a global entry
    already exists, so a per-project-only user is never orphaned
    (`heal_stale_registration`, surgical + atomic; other `mcpServers` preserved).
    `codevira init` global-mode also removes it right after writing the global
    entry, so re-init never leaves a duplicate.
- **`doctor` gains a `decision_collisions` check** that surfaces any collision
  the one-time startup heal wouldn't re-catch (18 checks total).
- **AGENTS.md carries a branded, token-guard usage line** — steers the agent to
  the codevira MCP tools and away from reading `.codevira/*.jsonl` directly
  (which would cost tens of thousands of tokens). The 5 KB block cap is now a
  hard cap.
- Fixed a `clean`-path bug: per-project Claude cleanup targeted
  `.claude/settings.json`, but the MCP entry lives in `.mcp.json`.

### Internal
- Extracted the shared decision-similarity core (`storage/reconcile.py`) used by
  `check_conflict`, `consensus`, supersede-on-write, and the cross-engineer
  reconcile — single source of truth for the Jaccard/overlap classification.

---

## [3.6.0] — 2026-06-27

### Added
- **Symbol / region-level decision locking.** A `do_not_revert` decision can now
  be scoped to a single function or class via a new optional `symbol` argument
  on `record_decision` (e.g. `record_decision(decision=…, file_path="auth.py",
  symbol="login")`). The content-aware lock then blocks only edits that land
  *inside* that symbol; an edit elsewhere in the same file downgrades to a warn
  (it can't revert the protected region). At PRE_TOOL_USE the file still holds
  the edit's `before` text, so the enclosing symbol is resolved by AST
  (Python) / tree-sitter (TS/JS/Go/Rust) without needing the graph indexed.
  Decisions with no `symbol` stay file-scoped — existing behavior is unchanged,
  and the file is only parsed when a locked decision is actually symbol-scoped
  (zero added cost for the common case). Restore strict file-level blocking
  with `CODEVIRA_DECISION_LOCK_CONTENT_AWARE=0`.
- **`codevira search` CLI.** Decision search is no longer MCP-only — search
  from the terminal: `codevira search "retry policy"` (rich table),
  `--all-projects` to search every registered repo, `--json` for a
  machine-readable payload, plus `--limit` / `--full`.
- **Cross-project decision search.** `search_decisions(query, all_projects=true)`
  now searches *every* registered project's decision store — not just the
  current one — each result tagged with the `project` + `project_path` it came
  from. Recall how you solved something in another repo without leaving this
  one. Reuses the same per-project FTS5 search (identical per-project ranking +
  superseded filtering); the union is **interleaved by per-project rank** (raw
  BM25 scores aren't comparable across repos, so each project's best gets fair
  representation). Skips moved/ghost projects and invalid roots, dedups by
  resolved path, caps the fan-out, and one project erroring never sinks the
  search. Default `all_projects=false` keeps the current-project behavior
  byte-for-byte unchanged.
- **`codevira status` shows activity counts.** Beyond Graph Nodes (a flat file
  count), the panel now reports Symbols, Edges, and Decisions — counts that
  move as you edit code and record decisions, so status reflects progress
  instead of a number that barely changes.

### Fixed
- **Anti-Regression fix-history is now populated.** `scan_git_log()` is wired
  into the startup daemon thread, so the fix-history DB the hero reads is
  actually built (it previously had no production caller). Gated by
  `CODEVIRA_NO_GIT_SCAN`; runs only at startup.
- **Native edits reach working memory.** `memory_fanout` now also fires from the
  Claude Code hook path, so native `Edit`/`Write`/`Bash` populate working
  memory — not just codevira's own MCP tool calls.
- **Decision-ID minting is collision-safe.** Next-ID generation now scans the
  full store for `max(id) + 1` instead of trusting the last/tail record, so a
  rewrite that leaves a lower id at the tail (junk cleanup, compact,
  cross-project repair) can no longer re-issue an existing id and clobber a
  record (including `do_not_revert` decisions).
- **`codevira index --full` now truly rebuilds the graph.** The graph-only
  index path (the only path since v2.2.0) called the incremental
  `generate_graph_sqlite`, whose file-node loop is add-if-absent — so a
  re-index of an already-built project added 0 new nodes and printed a
  confusing `Graph built: 0 nodes, N edges`. `--full` now clears the graph
  first (new FK-cascading `SQLiteGraph.clear()`) and the result reports the
  real `nodes_total`, so the count is honest and node metadata is refreshed.
- **Dropped the misleading "Semantic search unavailable — reinstall codevira"
  notice.** Semantic code search (chromadb / torch) was removed in v2.2.0 and
  is on hold (D0000PV / D0000XY); `_check_search_deps()` is hardcoded `False`,
  so that notice printed on *every* index and pointed users at an upgrade that
  could never restore it. Graph-only is the normal, complete result.
- **Graph node count now tracks the filesystem.** Indexing was add-if-absent
  and never pruned nodes for deleted files, so the graph — and `codevira
  status`'s node count — only ever grew; it never shrank when you removed a
  file. A new FK-cascading `SQLiteGraph.remove_node` plus a prune pass in
  `generate_graph_sqlite` now drop nodes whose source file is gone, so the
  count reflects reality on every index.

## [3.5.0] — 2026-06-19

### Added

- **Summary-first decision payloads + `expand` (E1).** `search_decisions` and
  `list_decisions` now default to compact rows (one-line decision + key
  fields), dropping the heavy per-row snippet/origin. A new `expand(ids=[…])`
  tool fetches full records on demand. `full=true` still works;
  `CODEVIRA_DECISION_DETAIL=full` restores the pre-E1 verbose default. (D0000ZQ)
- **Read-only session-transcript ingest (E2).** `codevira reflect
  --from-sessions` scans local Claude Code / Codex / Gemini logs, heuristically
  flags tool failures + user corrections (no LLM), and folds a sanitized,
  capped digest into the existing reflect pipeline. Candidates only — never
  auto-creates decisions. (D00010W)
- **Read-side relevance eval (E3).** `codevira eval` measures whether the read
  surface surfaces the right memory (recall@k / MRR / precision) on cases
  self-derived from real `.codevira/` memory — no hand-maintained fixtures.
  Deterministic lexical scoring by default; LLM-as-judge offline. Non-gating.
  (D00010Y)
- **Learned hot-path weight tuning (Phase 13).** `codevira tune-weights` learns
  `relevance_inject`'s ranking weights from real memory using the E3 eval as
  its objective, persisting only a meaningful win. Opt-in at the hot path via
  `CODEVIRA_LEARNED_WEIGHTS` (default off, fallback to shipped defaults),
  cached per process for prompt-cache stability. (D00010Z)
- **Multiple managed memory files (E4).** The marker-block writer can now
  maintain `CLAUDE.md`, `GEMINI.md`, and `.cursor/rules/codevira.mdc` in
  addition to `AGENTS.md`, configured via `.codevira/config.yaml:
  managed_files`. Default stays `AGENTS.md`-only (the rest are opt-in). Shared
  markdown files preserve everything outside the markers byte-for-byte; the
  Cursor `.mdc` is a dedicated codevira-owned file with valid frontmatter.
  Re-runs are idempotent, and the session-transcript scanner skips the injected
  block so it can't re-ingest its own output. (D000110)
- **Opt-in synonym recall widening (E5).** A no-dependency, curated dev-domain
  synonym map widens FTS5 queries so a search in one vocabulary recalls a
  decision recorded in a synonymous one (e.g. `database` → `postgres`). Enable
  with `CODEVIRA_SYNONYM_WIDENING=1`; default off (the E3 eval showed it trades
  a little ranking precision for recall, so it's opt-in). The `[semantic]`
  embedding extra remains deferred (on-device model on hold). (D000113)

### Changed

- **Content-aware decision lock (Phase 18).** The lock no longer hard-blocks
  every edit to a file that holds a `do_not_revert` decision. A non-additive
  edit only blocks when its diff shares salient tokens with a locked decision's
  subject; a provably-orthogonal edit downgrades to a warn (decisions still
  surfaced). Restore strict file-level blocking with
  `CODEVIRA_DECISION_LOCK_CONTENT_AWARE=0`. (D00010B)

### Fixed

- **`doctor` `ghost_projects` false positive.** The check now delegates to the
  canonical project inventory (`_project_inventory`) instead of its own cruder
  rule, so `doctor` and `codevira projects` agree — empty leftover dirs are
  *stale*, not ghosts. (D0000Z4)
- **Test isolation leak.** The autouse test fixture only isolated the global
  `~/.codevira/`, leaving the per-project store resolving from the repo cwd —
  so tests calling `record()` without their own project fixture wrote to the
  real `.codevira/decisions.jsonl`. It now chdir's into a throwaway project,
  so no test can reach real memory. (D00010X)
- **Reconciled the two outcome stores (Phase 17).** The confidence surface
  (SQLite) and the digest/replay/skills surface (JSONL) each ran an independent
  git analysis and could label the same decision differently. Both now delegate
  to one shared `indexer.outcome_classifier.classify_outcome`, so they agree by
  construction. A git failure now means "can't classify" rather than the old
  optimistic "kept". (D000112)
- **`get_signature` JS/JSX accuracy (Phase 16).** Documented + regression-tested
  the existing TS/TSX/JS/JSX support (the docstrings + unsupported-extension
  error message had omitted JavaScript). (D000111)

## [3.4.0] — 2026-06-15

### Added

- **`codevira projects` cleanup + staleness.** The project inventory now
  shows a relative-age column (`today` / `5d ago` / `stale 45d`) so you
  can see at a glance which registered projects have gone cold. Pytest
  tmp dirs and `/tmp` scratch projects are kept out of the registry at
  the source (a registration guard on ephemeral paths; tests opt back in
  with `CODEVIRA_ALLOW_EPHEMERAL_PROJECT=1`) and hidden from the human
  listing by default (shown with `--all`, always present in `--json`
  tagged `ephemeral: true`). New `codevira projects archive <name>`
  removes a project from the registry by name or path — files and data
  dir untouched. (D0000PT)

- **Per-call project resolution for Claude Desktop.** Claude Desktop is a
  single global server with no per-conversation workspace signal, so it
  could only ever bind to one project. Now, for `CODEVIRA_IDE=claude_desktop`,
  the active project is resolved per tool call from the call's `file_path`
  (walking up to the enclosing `.codevira/`), and is sticky for path-less
  follow-ups — so codevira's memory follows whichever project you're
  working in, across all of them. Strictly workspace-bound IDEs (Claude
  Code / Cursor / Windsurf) are unaffected (gated). Best-effort and
  read-safe (the per-root data-dir cache re-resolves on switch).

### Fixed

- **Project binding: the MCP server could resolve the WRONG project.** A
  user-scope codevira server (one shared entry, launched with no `cwd` /
  `--project-dir` / `CODEVIRA_PROJECT_DIR`) had no project binding and
  fell through to cwd discovery — frequently resolving to a *different*
  project than the one open in the editor (cross-project memory
  contamination: decisions/graph/sessions read from project A while you
  work in project B). The server now resolves the active project from the
  MCP client's workspace **roots** (Claude Code, Cursor, Windsurf all
  expose these) on the first tool call, when not explicitly pinned. It
  re-binds **only** to an already-initialized codevira project (`.codevira`
  present), so a monorepo workspace root or a fresh repo can't hijack a
  working setup; explicit `--project-dir` / `CODEVIRA_PROJECT_DIR` pins are
  always respected; and the lookup is bounded by a timeout so it can never
  hang dispatch. Upgrade + restart your MCP server to pick this up.
  (D0000RO)
  - **Windows / UNC** workspace roots are now parsed correctly
    (`file:///C:/...` and `file://host/share/...`) — the binding worked on
    POSIX but silently failed / mis-bound on Cursor & Windsurf (Windows).
  - **HTTP transport** skips the roots-binding hook entirely: the HTTP
    server shares one process across sessions, so a process-global binding
    would cross-contaminate; stdio is unaffected.
  - **Brand-new projects** bind correctly: a fresh `.git` workspace root
    is now bound when the inherited cwd isn't a codevira project, so
    `.codevira` no longer gets auto-created in the wrong directory (a
    monorepo cwd that already holds a real project is never overridden).
  - **`codevira doctor`** gains a `project_binding` check that shows how
    the project resolved (explicit pin vs. workspace) so you can verify
    you're bound to the right project.

- **Honest `search_decisions` tool description.** It claimed "hybrid BM25
  + semantic; self-calibrating threshold" while the implementation is
  pure FTS5 keyword/BM25 — the wording misled calling agents into
  expecting semantic recall and gibberish-rejection that don't exist. Now
  it accurately says keyword-only and points to `list_decisions` /
  `list_tags` for zero-keyword-overlap concepts.

- **Engine false-positive: additive `Write` no longer hard-blocked.** The
  `decision_lock`, `blast_radius`, and `anti_regression` policies key on
  the `--- before / --- after` diff envelope. `Edit`/`MultiEdit` always
  produced it, but `Write` passed raw file content, so the additive-edit
  guards were silently bypassed and a purely-additive full-file `Write`
  to a locked or high-fan-in file was blocked as if it were destructive
  (forcing users to disable enforcement). The wiring layer now
  synthesizes an honest envelope for `Write` by reading the current
  on-disk content as the `before` block, via a shared
  `_diff_envelope.synthesize_proposed_diff` helper used by both the
  Claude Code hook and the MCP dispatch path. A `Write` that removes or
  changes existing lines still blocks — the moat is unchanged. (D0000PW)
  `anti_regression` deliberately keeps its pre-v3.4.0 no-op behavior on
  full-file `Write`s: its keyword-overlap revert heuristic is calibrated
  for small Edit hunks and would false-block additive overwrites if run
  over a whole file, so Writes are skipped there (Edit/MultiEdit revert
  detection is unaffected).

- **Blast-radius veto: "Affected files" list was always empty.** The
  policy read `impact["affected"]`, but `get_impact` / `signals.impact`
  return the list under `affected_files`. The block fired correctly but
  the diagnostic never showed *which* files were impacted; now it does.

- **Docs accuracy.** The README tagline implied hard edit-blocking works
  everywhere — it's Claude Code only (other IDEs get the same decisions
  as AGENTS.md guidance). Tagline corrected to match the body, which was
  already scoped correctly.

### Changed

- **CI: opt into Node.js 24 for GitHub Actions.** GitHub forces Node.js
  24 on runners from 2026-06-16; the CI and Pages workflows now set
  `FORCE_JAVASCRIPT_ACTIONS_TO_NODE24=true` to adopt it ahead of the
  deadline and silence the deprecation warnings.

### Docs

- **Public "What's next" roadmap.** `ROADMAP.md` gains a current-release
  summary and a priority-ordered, *directional (not dated)* "What's next"
  table — summary-first payloads (E1), session-transcript ingest (E2),
  eval harness (E3), managed memory files beyond `AGENTS.md` (E4), and an
  opt-in `[semantic]` recall extra that stays **off by default** (E5),
  plus TypeScript `get_signature`, finer-grained decision locking, and
  learned hot-path tuning. The README `## Roadmap` section now surfaces
  the same "Next up" list inline. The on-device-model track is marked
  deferred (folded into E5's opt-in path).

- **README "What's new" + counts refreshed to v3.4.0.** The README's
  "What's new" section was still headlined v3.1.1; it now leads with
  v3.4.0 (binding, honest docs, `projects`, per-call resolution, engine
  fix) and bridges 3.1–3.3 with a pointer to the CHANGELOG. Stale
  surface counts corrected to the verified current numbers: **49**
  surfaced MCP tools (was "24"), **21** CLI commands (was "15"), **8**
  engine policies (was "6").

---

## [3.3.0] — 2026-06-13

### Added

- **Update-available notice** — codevira CLI commands now print a short
  stderr notice when a newer release is on PyPI (homebrew/gh/npm style):
  `✦ Update available: codevira 3.2.0 → 3.3.0`. Zero latency by design:
  the command path only reads a 24h-TTL cache
  (`~/.codevira/update_check.json`); a detached fire-and-forget
  subprocess refreshes it, so the notice appears on the next run.
  Never fires for `codevira serve` (MCP stdio) or `codevira engine`
  (hook hot path); pre-releases never notify; offline degrades to
  silence. Opt out with `CODEVIRA_NO_UPDATE_CHECK=1`.

- **Preference capture (Phase 4, D0000LU)** — codevira now learns how you
  like your AI to work, with zero rules and near-zero token cost:
  - `prompt_capture` engine policy records every user prompt (sanitized,
    size-capped) to `.codevira-cache/prompts.jsonl` — no keyword/regex
    guessing about what "looks like" an instruction.
  - New `distill_preferences` MCP tool: at session end (a throttled
    Stop-hook nudge asks for it — ≥10 pending prompts, 24h cooldown),
    one host-LLM call via MCP sampling extracts durable preferences
    ("keep answers short", "tests first") into
    `~/.codevira/global.db` `global_preferences` — user-scoped,
    cross-project, and already covered by `codevira export setup`.
    Degrades to a `rendered_prompt` stub without sampling support.
  - New `search_preferences(category)` MCP tool — documented in
    CLAUDE.md/AGENTS.md guidance for several versions but never
    actually implemented until now.
  - `get_session_context` gains an optional one-line `style` panel
    (top-3 communication preferences, ~30 tokens, omitted when empty).

- **`codevira export setup` + `codevira import` — one-command machine
  transfer.** Bundles the project's `.codevira/` canonical memory plus
  your `~/.codevira/global.db` learning (preferences + rules, exported
  as JSONL) into a single tar.gz; `codevira import <archive>` restores
  the project memory and MERGES global learning through the existing
  upsert semantics, so the destination machine's own learning survives.
  The global `projects` registry and per-project indexes are deliberately
  excluded (machine-specific / rebuildable — no path-remap needed).
  Import refuses to overwrite a non-empty `.codevira/` without `--force`
  (which snapshots it to `.codevira.pre-import-<ts>/` first), validates
  archives against path traversal, and degrades gracefully when no
  global.db exists.

- **`session_log_enforcer` STOP-outcome instrumentation.** v3.2.0 claimed
  warn-mode "instruments how often the gap exists" but persisted nothing —
  warns went to stdout and vanished, so the planned data-gated `warn`→`block`
  default flip had no data to gate on. STOP evaluations are now appended to
  `.codevira-cache/enforcer_outcomes.jsonl` (per-machine, gitignored,
  256KB size-cap with single-file rotation) with outcome codes
  `skip_no_commits` / `compliant` / `gap_warned` / `gap_blocked`.
  Instrumentation is best-effort: a failed write never changes the verdict.
  Default mode stays `warn`; the `block` default flip is deferred until the
  recorded outcomes confirm low noise.

### Fixed

- **Enforcement precision: additive edits no longer false-veto.** Both
  hard-block policies vetoed legitimate edits while codevira was
  dogfooded on its own repo:
  - `blast_radius_veto` treated any ADDED `def`/`class` as a public
    signature change. A function that didn't exist cannot have callers —
    now only removed/modified signatures veto. Renames still block
    (a rename always removes the old signature).
  - `decision_lock` blocked ANY edit to a do_not_revert file, even
    pure insertions that cannot revert anything. Pure-insertion edits
    (every existing line survives, order preserved) now downgrade to a
    warn that still surfaces the locked decisions for self-checking;
    removals, modifications, reorders, and full Writes still block.

- **`codevira export` now reads the v3.x canonical JSONL store.**
  Since the v3.0 storage migration, `codevira export decisions` (and the
  automatic pre-`reset` safety backup that shares its code path) dumped
  only the legacy `graph.db` SQLite tables — on a v3.x project it silently
  exported 0 rows while `.codevira/decisions.jsonl` held the real memory.
  JSON exports now source decisions/sessions/outcomes from
  `.codevira/*.jsonl` with a per-table fallback to `graph.db` for pre-v3
  projects, report per-table provenance (`jsonl` / `sqlite-legacy` /
  `missing`), and no longer require `graph.db` to exist. SQL format is
  unchanged (legacy graph.db dump) and still requires `graph.db`.
  Export payload `schema_version` bumped 1 → 2 (adds `table_sources`,
  `source_jsonl_dir`; `source_db` may now be `null`).

### Changed

- **CLI help text cleaned up.** `codevira --help` no longer leaks
  internal release archaeology: stale version promises ("[Preview,
  v1.7]", "ships in v3.2"), internal codenames ("Hero 8", "M2/M5/M6"),
  and references to the v2.x Chroma vector store (removed in v3.0) are
  gone. `reset --vectors` now correctly describes itself as legacy
  v2.x cleanup. No flag or behavior changes.

### Docs

- New FAQ entry: how to back up Codevira memory / move it to a new
  machine (canonical `.codevira/` vs rebuildable cache vs
  `~/.codevira/global.db`), verified against a simulated machine switch.
- Stale-content sweep ahead of v3.3.0: README tool tables now cover all
  49 surfaced tools (v3.1.0 memory subsystems + v3.3.0 preferences;
  removed the `get_decision_confidence` row — tool deleted in v2.2.0),
  `docs/architecture.md` updated to the v3.3.0 surface (49 tools,
  8 engine policies), CLAUDE.md reflect/enforcer sections updated to
  shipped reality, and the abandoned v1.2.0 `website/` directory
  (marketing tools deleted in v2.x/v3.0) removed.

## [3.2.0] — 2026-06-01 — Engine enforcement, sampling, soft-expire

### Added

- **`session_log_enforcer` policy** — closes the "before-you-finish"
  honesty gap CLAUDE.md downgraded to honor-system in v3.1.1. Listens
  on `SESSION_START` (records `{session_id, started_at, project_root}`
  to `.codevira-cache/active_sessions.jsonl`) and `STOP` (counts
  git commits since `started_at`, scans `.codevira/sessions.jsonl`
  for any entry in the session window). If commits > 0 AND no
  in-window log → emits `warn` via Claude Code's `systemMessage`
  channel with a `write_session_log(...)` call template. Default
  mode `warn`; opt-in `block` via `CODEVIRA_SESSION_LOG_ENFORCER_MODE=block`.
- Session log enforcer uses `git log --since=@<epoch>` rather than
  the locale-dependent ISO form so the count is correct on machines
  whose TZ is not UTC.
- **Graph viewer Q&A vocab expansion** — three new ask-the-graph
  patterns: `who decided X` (groups by IDE, surfaces cross-tool
  authorship), `when did we X` (chronological with first/last
  dates), `compare X and Y` / `X vs Y` (side-by-side top match per
  topic with outcome/protected badges).
- **`reflect()` real MCP `sampling/createMessage` path** — the v3.1.0
  stub deferred the actual LLM call to v3.2. v3.2.0 ships
  `reflect_async()` that calls
  `server_session.create_message(...)` when the connected client
  advertises sampling capability; persists the abstraction via
  `reflections_store.append` when `dry_run=False`. Any failure
  (no session, no capability, LLM error, malformed response)
  gracefully degrades to the v3.1.0 stub shape with a
  `sampling_error` diagnostic field for `codevira doctor`. The
  sync `reflect()` is retained for CLI callers.
- **`do_not_revert` soft-expire** — long-lived locked decisions can
  grow stale. `compute_dnr_soft_expire(decision, max_age_days=N)`
  returns `{soft_expired, age_days, max_age_days, effective_ts}`
  so consumers can surface "needs reaffirmation" without auto-
  flipping the flag. Default threshold 180 days; override via
  `CODEVIRA_DNR_SOFT_EXPIRE_DAYS` (0 = disabled). New MCP tool
  `reaffirm_decision(decision_id)` resets the clock by appending
  a `reaffirmed_at` amendment; the lineage is preserved in the
  JSONL log.

### Changed

- CLAUDE.md: removed the "Honest accounting (v3.1.x)" footnote that
  explained the gap was on the honor system. Replaced with engine-
  enforcement description + mode-switch documentation.

---

## [3.1.1] — 2026-05-30 — Hardening, viewer overhaul, G3, sync-observe-git

v3.1.1 is the hardening release that supersedes the brief 3.1.0
window. Same five memory subsystems, but the read/write surface
is tightened (secret scrubbing across every store), the viewer
graduates from "look at the graph" to "interrogate the memory"
(ranked search + Q&A + outcome lens + lineage trace), and the
last permanently-skipped gauntlet gate (G3 real-IDE smoke) ships
as a real check.

If you installed 3.1.0, `pip install --upgrade codevira` brings
you straight to 3.1.1. 3.1.0 is yanked: undocumented at release
time (this CHANGELOG entry didn't ship with it), superseded
without code regressions.

### Memory hardening

- **Secret scrubbing across every store.** M8 (reflections) and
  M3 (skills) already scrubbed; v3.1.1 brings parity to M2
  (working) and to `decisions_store.record` (decision text +
  context). One shared module: `mcp_server/storage/sanitize.py`.
  Patterns: api-key, Bearer, password, AWS AKIA, long hex,
  long base64. Scrub runs at the storage-write boundary so the
  secret never lands on disk in committed surfaces.
- **`commit_session` path-traversal hardening.** Previously
  `commit_session("../escape")` would write outside
  `.codevira/working_archived/`. Now validates `session_id`
  against `[A-Za-z0-9._-]+`; non-conforming inputs raise
  `ValueError`.
- **`skills_store.record(triggers={"tags": "git"})` rejected.**
  Previously a bare string would silently iterate as characters
  and persist `["g", "i", "t"]`. Now raises `ValueError` pointing
  the caller to wrap as a list.
- **BFS query-time crash fix.** `spatial._bfs_distances` now
  catches `sqlite3.DatabaseError` raised inside the query loop
  (not only at connect-time). A corrupt-bytes `graph.db` or a
  schema with missing `edges` table falls back to neighborhood-
  only mode instead of crashing `spatial_nearby`.
- **`skills_store.list_all(limit=0)` returns `[]`.** Previously
  the for-loop did append-then-check, returning the first row
  instead of empty.
- **`promote_skill_to_playbook` refuses archived skills.** A
  low-value skill (5+ consecutive failures OR 90+ days unused)
  is now refused unless `force=True` is passed. Previously
  promoted silently and competed with active skills.
- **`origin.current_origin` normalizes agent_model.** Whitespace
  and the literal strings `"null"` / `"None"` (any case) collapse
  to `None`. Downstream consensus-check string compares no longer
  see junk values.
- **Antigravity multi-target atomicity.** `inject_global_antigravity`
  + `_inject_antigravity` now snapshot each target's pre-write
  content. On any write failure, all successfully-written targets
  are restored from snapshot. Either every target is stamped or
  none — no asymmetric provenance state from a mid-iteration
  failure.

### Counter-decision discipline (schema change, back-compat)

`decisions_store.record` + `record_decision` MCP tool grew two
optional fields:

- `alternatives_considered: list[str]` — the strongest options
  you rejected. Surfaces in the viewer's rich-detail panel.
- `would_re_examine_if: str` — the condition that should force
  a re-examination. Pair with `do_not_revert=True` to turn the
  one-way ratchet into a self-documenting precondition.

Both fields are optional, sanitized on write, and tolerated as
absent/null on read for legacy records.

### `codevira graph` viewer overhaul

The viewer graduates from a passive force-layout to an active
interrogation tool. Major additions:

- **Ranked search panel.** Free-text queries now produce a
  top-K ranked panel under the search box (BM25-ish: token
  overlap + recency + protected boost). Each row: id, snippet,
  outcome badge, protected lock, score. Click any row →
  centers + selects + opens the rich detail panel.
- **Q&A intent detection** (no LLM dependency, pure regex).
  Four shapes today: `what did we decide about X`, `why did
  we pick X`, `what got reverted`, `what's protected`. Each
  produces a synthesized answer with clickable decision-id
  chips that jump in the graph.
- **Rich detail panel for decisions.** Surfaces the new
  counter-decision fields (alternatives_considered as a list,
  would_re_examine_if as an italic banner), context as a
  scrollable block, outcome badge in the title, and the full
  supersedes lineage chain (clickable predecessors + successors).
- **Outcome lens.** New "Outcome" choice in the lens dropdown.
  Colors decisions by classification: `kept`=green, `modified`=
  amber, `reverted`=coral, `unclassified`=gray. Legend shows
  per-bucket counts.
- **Lineage trace mode.** Click "trace" in the lineage block on
  any decision in a supersedes chain — everything dims, the
  chain stays full opacity with extra-thick warning-colored
  edges, camera fits to the chain. Esc exits.
- **`alternatives_considered` + `would_re_examine_if` surfaced**
  in the rich detail panel.
- **Search debouncing** (120ms trailing-edge) so the ranked-
  score pass doesn't lag on typing bursts at the 2000-node cap.

The viewer's underlying file split: `mcp_server/cli_graph.py`
shrank 84KB → 14KB by extracting the HTML/CSS/JS template into
`mcp_server/graph/template.html`. Public API unchanged.

### `codevira sync` auto-classifies outcomes

Every `codevira sync` (manual or automatic) now runs
`observe-git` as a best-effort tail step. The outcome lens in
the viewer + the Q&A "what got reverted" surface now have real
data on every sync — previously stayed gray because outcome
classification was opt-in. Non-git projects degrade silently.

### G3 — real-IDE smoke (the last stubbed gate)

`scripts/check_real_ide_smoke.sh` was a stub returning exit 2
("skipped") since v2.0. Now ships a real implementation:

- Locates codevira on PATH (the same binary IDE configs invoke).
- For each detected IDE config (Claude Code, Claude Desktop,
  Cursor, Windsurf, Antigravity — per-app + shared paths):
  validates JSON; "empty file" treated as not-configured;
  malformed JSON treated as hard fail.
- Verifies `codevira` (or `codevira-<safe_name>`) is registered;
  reports `env.CODEVIRA_IDE` state (pre-v3.1.0 installs show
  as missing with re-setup guidance).
- Spawns a real MCP stdio server (`codevira --project-dir <tmp>`),
  runs initialize + tools/list. Thresholds: initialize 5s budget
  (warm-load OK), tools/list 1s HARD (Claude Desktop disconnect
  class), tool count ≥20.

Evidence file now records `G3_real_ide_smoke: true` for the
first time since v2.0.

### Process / discipline

- **`test_cross_tool_universality` added to `make test-e2e`.**
  Previously the procedural lock (D000010) said "run test-e2e
  before changing engine policies." The gate only included
  `test_first_contact` + `test_product_invariants`. A bump to
  `_DEFAULT_MIN_SCORE` 0.10 → 0.25 broke the cross-tool wedge
  silently because the test that catches it wasn't in the gate.
  Reverted the bump; widened the gate; added a wedge-regression
  unit test (`TestCrossToolWedgeRegression`) so the same class
  of regression also fails at the fast unit-test layer.
- **`make release-verify-version` BSD sed fix.** The version
  drift check used `sed -E 's/.*=\s*"([^"]+)".*/\1/'` which is
  GNU-only; BSD sed (macOS default) doesn't recognize `\s` in
  `-E`. Replaced with `= *` (literal space).
- **CLAUDE.md "MUST"/"SHOULD" honesty.** The
  "before-you-finish" contract claimed `MUST call
  write_session_log` but no engine layer enforced it. Downgraded
  to STRONG RECOMMENDATION with explicit "engine enforcement on
  roadmap" note.
- **AGENTS.md idempotency.** `agents_md_generator.regenerate`
  now compares computed content vs existing and short-circuits
  when identical (no write, no mtime bump). Kills the
  perpetual uncommitted-drift loop where every codevira write
  bumped AGENTS.md even when content didn't change.

### Tests + suite

- Full project suite: 2538 → 2540 passing, 28 skipped, 0
  failures.
- Widened `make test-e2e` gate: 39 → 43 passing.
- All 4 product fixes verified end-to-end through the fresh-
  built wheel + against AgentStore's real memory.

### Locked decisions honored

D000010 procedural gate ran on every engine-policy change.
D000001 (atomic disk writes) honored. D000012 (project-root
validation) honored.

### Yanked

- **3.1.0 yanked 2026-05-30.** Same code shape; released
  without this CHANGELOG entry. Process gap, not code gap.
  Existing pins still work; new `pip install codevira` lands
  on 3.1.1 directly.

---

---

## [3.1.0] — Five memory subsystems + cross-IDE consensus

v3.1.0 adds five memory subsystems on top of the v3.0.x decision
log, plus a cross-IDE consensus layer. Every addition is additive
to the existing schemas; v3.0.x records continue to read without
migration. The MCP surface gains 22 new tools across the new
subsystems.

### v3.0.x storage prereq (ships first)

- **`refactor(jsonl_store)`** — extract `read_merged` / `compact` /
  `read_recent` from `decisions_store._read_merged` /
  `sessions_store.read_recent`. The five new memory subsystems
  share this amendment-overlay primitive instead of duplicating
  it. Tests cover amendment-chain-three-deep recursion semantics.
  Zero behavior change for existing callers.

- **`fix(session_id)`** — `decisions_store.record` and
  `sessions_store.write` now default `session_id` to
  `f"ad-hoc-{secrets.token_hex(3)}"` (e.g., `ad-hoc-a1b2c3`)
  instead of the literal string `"ad-hoc"`. Every concurrent IDE
  that didn't pass a slug previously collided into one bucket;
  the unique-per-call default fixes cross-IDE attribution.

### M1 — Origin tagging (provenance)

Every decision and session write now carries an `origin` block:

```json
"origin": {"ide": "claude_code", "agent_model": "...",
           "host_hash": "<12 hex chars>", "ts": "..."}
```

- `host_hash` = `sha1(uuid.getnode() bytes + username)[:12]` —
  stable per machine (MAC-based, `platform.node()` fallback),
  privacy-preserving (no plaintext hostname/username leaks).
- `CODEVIRA_IDE` env var read at MCP server startup; default
  `"unknown"`. `ide_inject.py` now writes `CODEVIRA_IDE=<ide_key>`
  into the MCP config block for all 10 supported IDE configs
  (Claude Code, Claude Desktop, Cursor, Windsurf, Antigravity —
  per-project + global).
- `check_conflict` response includes the candidate's `origin` so
  agents can see "this conflicts with a decision Cursor wrote 3
  days ago" instead of just an opaque decision_id.
- Reads tolerate `origin` absent (legacy v3.0.x records treated
  as `ide="unknown"`).

### M2 — Working memory

Bounded, decay-scored intra-session scratchpad.

- `.codevira-cache/working.jsonl` (per-machine, ephemeral,
  gitignored). Auto-populated by `post_tool_use` hook on Edit /
  Write / MultiEdit / NotebookEdit / update_node (importance 4),
  Bash (importance 3), tool errors (importance bumped to 7).
- 4 MCP tools: `working_add`, `working_get`, `working_promote`
  (to=decision|skill|playbook with check_conflict gate), and
  `get_working_context` (compact markdown for ReAct loops).
- Decay score: `importance × exp(-Δt_hours / 6) + 0.5 ×
  access_count`. Top-3 surfaces in `get_session_context`.
- Eviction = amendment tombstone; periodic compaction during
  `codevira sync`.
- CLI: `codevira working commit <session_id>` archives a
  session's live entries to
  `.codevira/working_archived/<session_id>.jsonl`.

### M3 — Skill library (procedural memory)

`.codevira/skills.jsonl` (canonical, team-shareable). FTS5
retrieval + composite ranking.

- `skill_fts` virtual table in the existing
  `.codevira-cache/fts5.sqlite`. Independent staleness key
  (`skill_source_mtime`) so the existing decisions tracking is
  unaffected.
- Composite ranking:
  `score = 0.5 × BM25_norm + 0.3 × tag_jaccard + 0.2 ×
  recency_decay(τ=30d)`. Never-used skills score 0 recency —
  reinforcement, not existence, drives the recency signal.
- 6 MCP tools: `record_skill`, `get_skill`, `apply_skill_outcome`,
  `list_skills`, `supersede_skill`,
  `promote_skill_to_playbook` (writes
  `.codevira/playbooks/<task_type>/<slug>.md`).
- Lifecycle states: `active` (default), `archived` (5 consec
  failures OR `unused_days ≥ 90` — configurable; do_not_revert
  exempt), `superseded` (final).
- M5 wires git-derived outcomes_writer to skill reinforcement (see
  below).

### M4 — Spatial memory

Activity heatmap + folder-tree neighborhoods + affordances.

- `.codevira-cache/activity.jsonl` (per-machine). Auto-emitted on
  Edit/Write via `memory_fanout` + on `decisions_store.record`
  when `file_path` is set. Schema: `{id, ts, node_id, kind:
  edit|decision_ref, session_id, origin, _schema_v: 1}`.
- 4 MCP tools: `spatial_nearby` (BFS ≤ 2 hops over the indexer
  graph + same-neighborhood union, ranked by `(1/(1+bfs_dist)) ×
  log(1+visit_count_30d)`), `spatial_heat`,
  `spatial_neighborhood`, `spatial_affordances`.
- Folder-tree neighborhoods (top-2 dir components, e.g.,
  `mcp_server/storage`). Project-overridable via
  `.codevira/neighborhoods.yaml`.
- Bundled `mcp_server/data/affordances.yaml` mapping file globs to
  task_type affordances (e.g., `mcp_server/tools/*.py` →
  `{add_tool, write_test}`). Project override:
  `.codevira/affordances.yaml`; bundled + project union per match.

### M5 — Skill induction wired to outcomes_writer

Closes the reinforcement loop. Two pieces:

- **Sessions schema additions**: `task_type` (`feature` | `bug` |
  `refactor` | `release` | `docs` | `other`) and `skill_ids: []`
  (skills used during the session). Additive; legacy sessions
  tolerate absence.
- **outcomes_writer fan-out**: when `observe_all()` classifies a
  decision as `kept` or `reverted`, each skill referenced via
  `skill_ids` on the same session gets `mark_used(success=…)`.
  Pre-builds a `{session_id → set[skill_id]}` index so the
  per-decision fan-out is O(1). Best-effort: skill errors log and
  drop without blocking the decision-outcome write.
- **CLI**: `codevira induce-skills [--apply] [--yes]` —
  deterministic induction (no LLM in v3.1.0). Pipeline: filter
  sessions with ≥80% kept; group by task_type; cluster by
  tag-Jaccard ≥ 0.5; keep clusters ≥3 sessions; render candidate
  skill with `name = "<task_type>: <top-3 tags>"`,
  `procedure = bullet-summary of session.task +
  decision.decision` (capped 30 lines).

### M6 — Consensus Phase B (cross-IDE conflict check, read-only)

- Per-IDE checkpoint files
  `.codevira/checkpoints/<ide_key>.json` keyed on
  `last_seen_decision_id` — zero-padded base-36 D-ids preserve
  monotonic ordering without clock drift.
- `consensus_store.scan_and_materialize()`: walks decisions with
  `id > checkpoint`, partitions by `origin.ide` into
  `current_corpus` + `foreign`, runs the reused `check_conflict`
  tokenize/Jaccard/overlap math on every pair, records matches as
  PC-prefixed rows in `.codevira/pending_conflicts.jsonl`.
- 2 MCP tools: `consensus_check`, `consensus_status`.
  `get_session_context` surfaces a top-3 panel sorted by
  `(do_not_revert × recency)`.
- CLI: `codevira consensus check`. Read-only — no amendment rows
  written on decisions.

### M7 — Consensus Phase C handshake (opt-in, default off)

Opt-in belief-revision protocol gated behind
`memory.consensus.handshake_enabled` in `.codevira/config.yaml`.

- New `config.py` helper for dotted-key lookups against
  `.codevira/config.yaml`.
- `propose_supersession` (cross-IDE) appends a
  `proposed_supersession` row with `expires_at = ts +
  handshake_timeout_days` (default 14, configurable). Same-IDE
  fast-path returns `{fast_path: True}` so the caller routes to
  `decisions_store.supersede` directly.
- `resolve_proposal(action: approved|rejected|withdrawn)`
  appends a resolution row carrying `resolver_origin`.
- `finalize_proposal(expired_unilateral=False)` — approved
  proposals turn into a real `decisions_store.supersede` call.
  Expired proposals require `expired_unilateral=True` (deadlock
  safety); the audit row records the force-finalize.
- 3 MCP tools: `consensus_propose_supersession`,
  `consensus_resolve`, `origin_of` (provenance lookup; always
  available).
- Row kind taxonomy in pending_conflicts.jsonl: `conflict` (M6),
  `proposed_supersession` (M7), `resolution` (M7).

### M8 — Reflections (durable LLM abstractions)

Generative-Agents-style abstractions over recent decisions +
sessions.

- `.codevira/reflections.jsonl` (canonical, committed) +
  `.codevira/reflection_proposals.jsonl` (review staging).
- `scrub_sensitive` strips api keys, Bearer tokens, passwords,
  AWS-style AKIA, long hex/base64 from source records before the
  LLM sees them.
- `build_source_context` aggregates sessions + decisions in the
  period window with plan caps (≤30 sessions, ≤100 decisions,
  ≤6 KB envelope).
- Bundled prompt template at
  `mcp_server/data/prompts/reflection_v1.md`.
- **MCP sampling integration scope**: v3.1.0 ships the storage +
  sanitization + prompt rendering + the API surface. The
  `sampling/createMessage` RPC that asks the host LLM for the
  abstraction is the **v3.2** deliverable. v3.1.0 `reflect()`
  returns `{sampling_supported: False, rendered_prompt,
  source_context, deferred_to: "v3.2"}`; the CLI accepts an LLM
  response via `--from-file`.
- 3 MCP tools: `reflect`, `get_reflections`, `list_reflections`.
- CLI: `codevira reflect [--period 7d] [--from-file PATH]
  [--apply] [--yes]`. Render mode prints the prompt;
  `--from-file` parses the LLM YAML response and writes a
  proposal; `--apply --yes` commits to `reflections.jsonl`.

### Schema versioning convention

All NEW JSONL stores (`working`, `skills`, `activity`,
`pending_conflicts`, `reflections`) carry `_schema_v: 1` on each
record. Readers tolerate absence (treats as v1). Existing
`decisions.jsonl` / `sessions.jsonl` are unchanged.

### `get_session_context` panels

Now carries five panels in addition to the existing roadmap /
recent decisions:
  - `working` — top-3 live entries (M2).
  - `consensus` — top-3 pending conflicts (M6) sorted by
    `(do_not_revert × recency)`.
The plan reserves panels for working, skills, spatial,
reflections in future ticks if value justifies the token cost.

### Tests

~450+ new tests across `tests/storage/`, `tests/test_tools_*`,
`tests/test_cli_*`, `tests/test_reflections.py`,
`tests/test_consensus_handshake.py`, etc. The full v3.1.0 suite
runs in <20s; zero regressions from the v3.0.x baseline.

### Locked decisions honored

The v3.0.0 locks remain intact:
- D000001 (atomic writes through `mcp_server/storage/atomic.py`)
- D000012 (WRITE-path forbidden-root validation via
  `ensure_dirs`)
- The v2.2.0 "no embeddings; FTS5 + Jaccard only" decision —
  M3's skill retrieval and M6's conflict check both use the
  existing FTS5/Jaccard infrastructure; no new embedding deps.

---

## [3.0.0] — 2026-05-27 — Lean, audited, opinionated

### Hardened (RC audit — rounds 2 + 3, pre-publish)

> Three rounds of audit ran against the v3.0.0 release candidate
> before publishing. Round 1 was the surface-cut + dead-code sweep
> already recorded in the 3.0.0 entry below. Rounds 2 and 3 were
> "what could silently break in production?" — and surfaced a
> family of concurrent-write bugs in the storage layer that the
> structured unit tests didn't catch.

- **NEW `mcp_server/storage/atomic.py`** — single canonical source
  for crash-safe file writes + Posix/Windows file locks. Every
  storage / tool / cli module that touches the on-disk product
  state now goes through this helper. Public API:
  `atomic_write_text(path, content, *, mode=None)`,
  `atomic_write_bytes(path, content, *, mode=None)`, and
  `file_lock(path, *, exclusive=True)` (context manager — Posix
  `fcntl.flock` + Windows sentinel-file fallback). Replaces 5
  hand-rolled copies that had drifted (manifest, digest,
  agents_md_generator, setup_wizard, jsonl_store). 11 unit tests
  pin the contract (basic write, utf-8, overwrite, mkdir, mode
  bits, no-leaked-tmp, 50-thread concurrency, binary, in-process
  serialization, auto-anchor, exception release, Windows-sentinel
  codepath via monkey-patched `sys.platform`).

- **Concurrent-write race fixes (rounds 2 + 3).** Two distinct
  race shapes were caught under 50-thread stress:
  - *Atomic-rename race* (round 2). `manifest.yaml`, `digest.jsonl`,
    and `AGENTS.md` writers used a fixed `<path>.tmp` suffix; two
    threads' `os.replace()` calls raced on the rename target,
    producing `FileNotFoundError: <path>.tmp` warnings. The
    decisions themselves still landed safely (`jsonl_store.append`
    uses fcntl-locked I/O); only the CACHE files lost data. Fixed
    by per-write unique tmp via `tempfile.mkstemp` (and now
    consolidated through `storage/atomic`).
  - *Lost-update race* (round 2 caught manifest; round 3 caught
    roadmap). Read-modify-write paths (`manifest.incremental_add`,
    `roadmap._save_roadmap`) had no lock — 50 concurrent updates
    landed as ~37 because the last save() won. Fixed by
    `atomic.file_lock` around the whole read-modify-write. Three
    new regression tests in `tests/storage/test_concurrent_writes.py`
    pin the invariants: zero rename warnings under 50-thread
    record_decision, manifest counts match JSONL, roadmap phases
    all land. P9 invariant test (corrupt manifest → decision
    still persists in JSONL) added too.

- **Cross-process safety proved** (`tests/storage/test_cross_process_writes.py`).
  Round-2 fixes were thread-safe but not yet proven process-safe —
  two `codevira` MCP server processes (Claude Desktop + Cursor
  running together) racing on the same project's roadmap could
  still lose updates if the `fcntl.flock` contract didn't survive
  process boundaries. Two new tests spawn 20 subprocesses via
  `multiprocessing.spawn` and assert: 20 concurrent
  `decisions_store.record` → 20 unique IDs; 20 concurrent
  `roadmap.add_phase` → all 20 phases land in roadmap.yaml.

- **Engine policy storage-correctness audit.** Each of the 6 active
  engine policies (`anti_regression`, `blast_radius`,
  `decision_lock`, `post_edit_refresh`, `relevance_inject`,
  `token_budget`) was read line-by-line to confirm it reads from
  the v3.0.0 storage layer, not the legacy SQLiteGraph paths.
  One drift found: `signals.graph` round-2 fix added v3.0.0
  `.codevira-cache/graph.sqlite` as the priority-1 resolution
  tier — pre-fix it only checked v1.5 / v1.6 paths, structurally
  silencing `BlastRadiusVeto` and the `DecisionLock` no-rationale
  branch on every v3.0.0 project. Similarly `signals.decisions`
  was rewired to read JSONL (was reading a SQL table that no
  longer exists in v3.0.0).

- **MCP tools/list inputSchema audit.** All 23 surfaced MCP tools
  validated for schema consistency (every required field in
  properties, every tool has a description, every schema is
  `type: object`). Zero issues.

- **NEW `scripts/chaos_smoke.py`** — adversarial probe of the
  storage layer with 8 attack categories / 29 sub-tests (null
  bytes, 1 MB decision text, path traversal in `file_path`,
  control chars, SIGKILL during fcntl.flock, manually-corrupted
  JSONL/YAML/AGENTS.md, 200-thread mixed-op storm, 20-thread
  lock contention, symlink traversal via
  `AGENTS.md → /etc/passwd`, 7 malformed JSON-RPC payloads to
  `codevira serve`, read-only `.codevira/` dir). Result on
  current commit: 29 PASS / 0 FAIL. Notable findings (not bugs,
  design choices worth surfacing):
  - All adversarial decision inputs are accepted (no validation
    today; trust-the-agent design). v3.1 candidate for sanitization.
  - Symlink safety is automatic: `atomic.os.replace` replaces the
    symlink itself, not the target, so an attacker who plants
    `AGENTS.md → /etc/passwd` can't escape the project root.
  - fcntl.flock survives SIGKILL of the holder (kernel reaps
    fd-bound locks).

- **`check_conflict` asymmetric-overlap detector for contradictions
  against `do_not_revert` decisions.** The original v2.2.0 implementation
  used pure symmetric Jaccard similarity with a 0.60 threshold — which
  misses the common contradiction shape where a terse new decision
  shares 3 of its 4 content tokens with a longer protected decision
  (Jaccard = 3/9 = 0.333, below threshold; overlap coefficient =
  3/min(4,8) = 0.75, above threshold). Caught by the AgentStore
  system test (`scripts/system_test_agentstore.py::A9`).

  Fix adds an asymmetric overlap-coefficient path that fires ONLY
  for candidates with `do_not_revert=True` AND with at least 3 shared
  tokens AND with symmetric Jaccard below 0.60 (the
  re-affirmation filter — re-recording a protected decision verbatim
  still hits the duplicate path, not the new asymmetric path).
  Duplicate detection itself (against any decision) stays symmetric +
  conservative (Jaccard ≥ 0.60) — the change is conflict-specific.

  Response shape adds `match_shape` (`"duplicate"` |
  `"asymmetric-conflict"`), `jaccard`, `overlap_coefficient`,
  `shared_tokens` per match entry + a top-level `thresholds` dict.
  Existing `threshold_used` field preserved for v2.x callers.
  17 new unit tests in `tests/test_check_conflict.py` pin both
  regimes + the re-affirmation filter.

- **Repointed 11 more unguarded writes at `storage.atomic`** —
  the round-3 write-site sweep found `auto_init` (config.yaml +
  metadata.json), `cli_init` (config.yaml + enforcement.yaml +
  .gitignore), `http_server` (bearer token, +0o600 mode),
  `cli_uninstall` (settings.json + AGENTS.md, 3 sites),
  `cli_hooks_admin` (settings.json — was fixed-suffix tmp race),
  `cli.py` (legacy `cmd_configure` + git hook write), `cli_export`
  (JSON + SQL exports — both had fixed-suffix tmp races),
  `cli_replay`, `log_retention`, `migrate`, and
  `indexer/graph_generator` (roadmap stub). All now crash-safe via
  the shared helper.

- **Doctor dogfooded against a real project + a fresh init.**
  Fresh `codevira init` followed by `codevira doctor` = 13 pass /
  1 warn (pre-existing ghost dirs from earlier testing) / 0 fail.

### Added (2026-05-26 dogfood batch)

- **`codevira graph`** — render the project's decision memory as a
  single self-contained, interactive HTML file (nodes = decisions,
  edges = supersedes lineage) with a client-side query/filter box and
  details panel. Zero runtime dependencies, no server, works offline;
  reads the canonical `.codevira/decisions.jsonl`. Inlined JSON escapes
  `<` so decision text can't break out of the data island. Output
  defaults to `.codevira-cache/memory-graph.html`. (D000016)
- **`summary_only` on `list_decisions`** — parity with
  `search_decisions`: returns the tiny `{id, summary, do_not_revert}`
  shape and takes precedence over `full`. (D000015)
- **`CODEVIRA_TOOL_PROFILE=lean`** — opt-in environment variable that
  trims the advertised MCP `tools/list` from 24 to 11 daily-driver
  tools (~46%, ~1.9K fewer tokens per session). Default advertises all
  tools; hidden tools still work when called explicitly. (D000018)

### Fixed (2026-05-26 dogfood batch)

- **`ensure_dirs()` refuses a forbidden project root** ($HOME / system
  dirs) on the v3.0.0 JSONL write path — the WRITE-side counterpart of
  the guard `get_data_dir()` already applied. Closes a trap where a
  *global* MCP config (e.g. Claude Desktop, no cwd, no
  `CODEVIRA_PROJECT_DIR`) resolved the root to `/` and silently created
  `/.codevira` or `$HOME/.codevira`. Raises a WHAT+WHY+FIX error naming
  `CODEVIRA_PROJECT_DIR`; read paths stay graceful. (D000012)

### Changed (2026-05-26 dogfood batch)

- Trimmed the longest MCP tool description (`record_decision`) to cut
  per-session token cost while preserving its `do_not_revert` +
  `supersede`/`set_decision_flag` guidance. (D000018)

### Known limitations (shipping in 3.0.0; tracked for a later release)

- **Graph spec vs implementation drift.** `paths.graph_cache_path()`
  documents the v3.0.0 spec location as
  `<project>/.codevira-cache/graph.sqlite`, but `indexer/` and
  `tools/graph.py` still write to / read from
  `<data_dir>/graph/graph.db` (the legacy v1.6 centralized
  location). Runtime behavior is correct — everyone agrees on the
  centralized location and `signals._load_graph()` finds it via
  the fallback chain. The spec-truthfulness gap should be
  reconciled in v3.1 with a migration step for existing installs.

- **Decision input sanitization is deliberately absent.** Null
  bytes, 1 MB text, path traversal in `file_path`, control
  characters, and empty strings are accepted today. The chaos
  harness surfaced this; a v3.1 hardening pass could add
  per-field validation without breaking the trust-the-agent
  default.

- **Cross-process flock tested on macOS only.** The
  `multiprocessing.spawn` context is the same on Linux CI, but
  the cross-process test has not been exercised on Windows
  (where the helper uses the sentinel-file fallback instead of
  fcntl).

- **`relevance_inject` can surface weakly-related decisions on
  short prompts.** The current SessionStart / UserPromptSubmit
  injection scores tag + file + FTS5-BM25; with the v3.0 default
  `min_score=0.10`, the top FTS5 hit alone (~0.10) is enough to
  clear the gate on prompts with no tag or file overlap. Tightening
  the gate naively breaks the core cross-tool wedge
  (`tests/e2e/test_cross_tool_universality.py`) — FTS-only recall
  IS the keyword-search path for tagless / file-less queries from
  Cursor / Windsurf / Antigravity. A proper fix needs a
  precision/recall benchmark with a corpus of real prompts +
  decisions and a multi-prompt e2e test added BEFORE the threshold
  change. Deferred to v3.0.1.

---

### Initial 3.0.0 RC milestone (2026-05-22)

> **Major version bump.** This is the biggest API contraction since
> v2.0 shipped: 21 MCP tools deleted, 8 CLI subcommands deleted,
> per-IDE nudge file matrix collapsed to AGENTS.md only, IDE
> detection hardened from "directory exists" to "binary on PATH +
> valid config file." The cuts are subtractive — any v2.x user who
> upgrades will lose surface they MAY have been using. SemVer
> requires the major bump.
>
> The driver: a 2026-05-22 surface-cut audit (see
> `docs/audit-2026-05-22.md`) traced 5 categories of user
> complaints to overgrown surface, false-positive IDE detections,
> and "junk left behind" after uninstall. v3.0.0 fixes all five
> categories. See `docs/surface-cuts-2026-05-22.md` for the
> per-item kill list.
>
> v3.0.0 includes everything in the unreleased v2.2.0+ work plus
> two additional pieces:
>   - Full dead-code sweep across the whole repo (~3,800 lines
>     removed) after the surface cuts surfaced obviously-dead
>     internal helpers
>   - IDE auto-detection hardened: strong signals only, ``--force``
>     escape hatch, no more silent-filter on `--ide` for
>     undetected IDEs

### Added

- **`codevira uninstall` command (Phase 5).** Reverses every system
  write made by `codevira init` / `codevira setup`: drops the MCP
  entry from `~/.claude.json`, deletes `~/.claude/hooks/codevira-*.sh`,
  strips codevira-tagged registrations from `~/.claude/settings.json`,
  removes per-project `.codevira/` + `.codevira-cache/` dirs, and
  strips the codevira marker block from each project's `AGENTS.md`
  (preserves user content outside the markers byte-for-byte). Optional
  `--keep-data` skips per-user `~/.codevira/`. Closes the audit's
  "uninstalling left junk" complaint — `pipx uninstall codevira` used
  to leave ~15 system touch points behind.

- **`codevira setup --force`.** Escape hatch for the rare case where
  codevira's IDE detector misses an install (portable binary not on
  PATH, non-standard config location). Without ``--force``, passing
  `--ide cursor` on a machine where Cursor isn't auto-detected raises
  a clear error pointing at the flag. The v2.x silent-filter behavior
  (which made ``setup --ide cursor`` exit 0 with no output and no
  config on Cursor-less machines) is gone.

- **Legacy per-IDE nudge back-compat sweep** in `codevira uninstall`:
  for upgraders from v2.1.x, also strips codevira marker blocks from
  `CLAUDE.md`, `GEMINI.md`, `.cursor/rules/codevira.mdc`,
  `.windsurfrules`, `.github/copilot-instructions.md`.

- **`record_decision` MCP tool now forwards `tags` and `force`** —
  these were silently dropped by the dispatch layer in v2.x; now
  agents' tag intent actually persists when loop-calling the endpoint.

### Changed

- **IDE auto-detection hardened (mcp_server/ide_inject.py).** Each
  detector now requires a STRONG signal: either the IDE's binary on
  PATH, or a verified config file (not just a parent dir). v2.x had
  three WEAK detectors (Claude Desktop, Antigravity, Continue.dev)
  that fired on the presence of an empty directory — false positives
  that caused codevira to write MCP config for IDEs the user never
  installed. v3.0.0 cross-checks.

  | IDE             | v2.x signal                    | v3.0.0 signal                                    |
  |-----------------|--------------------------------|--------------------------------------------------|
  | Claude Code     | `.claude/ OR claude on PATH`   | `claude on PATH`                                 |
  | Claude Desktop  | parent dir of config exists    | config FILE exists AND parses as JSON            |
  | Cursor          | `~/.cursor/ OR cursor on PATH` | `~/.cursor/ AND (mcp.json OR cursor on PATH)`    |
  | Windsurf        | `~/.windsurf/ OR ~/.codeium/…` | actual mcp_config.json exists in either location |
  | Antigravity     | `~/.gemini/ exists`            | `~/.gemini/antigravity/mcp_config.json exists`   |

- **`setup_wizard.detect_targets`** raises a clear ``ValueError`` on
  `--ide <name>` for known IDEs that weren't auto-detected (use
  `--force` to override). v2.x silently filtered the request, which
  produced the worst possible UX: command exit 0 with no output.

- **Per-IDE nudge files collapsed to AGENTS.md only.** The setup
  wizard now writes exactly one nudge file (`AGENTS.md` via the new
  `mcp_server.storage.agents_md_generator`) regardless of which IDEs
  are detected. Per-IDE duplicates (`CLAUDE.md` / `GEMINI.md` /
  `.cursor/rules/codevira.mdc` / `.windsurfrules` /
  `.github/copilot-instructions.md`) were pure surface bloat — every
  modern AI tool reads AGENTS.md natively.

- **`codevira doctor`'s `nudge_files` check** rewritten to verify
  AGENTS.md only; fix command updated to `codevira sync`.

- **`mcp_server.global_sync`** gutted from a 187-line bidirectional
  preference + rule sync to a ~90-LOC project-registry helper. New
  primary entry: ``register_current_project()``. v2.x
  ``import_global_to_project`` kept as a back-compat alias.

- **MCP prompt library** pruned from 5 templates to 1
  (``onboard_session``). The 4 deleted templates referenced MCP tools
  that the audit deleted (analyze_changes, find_hotspots,
  get_learned_rules, get_preferences, get_project_maturity,
  list_open_changesets, export_graph, list_nodes, search_codebase).

### Removed

**MCP tools (46 → 24, –48%):**

- Batch 1 — Changesets:
  `start_changeset`, `update_changeset_progress`, `complete_changeset`,
  `list_open_changesets` (entire feature; ~zero real users).
- Batch 2 — Preferences + learned rules:
  `get_preferences`, `get_learned_rules`, `retire_rule` (auto-extracted
  signals were noise more than signal).
- Batch 4a — Vestigial graph helpers:
  `update_node`, `list_nodes`, `add_node`, `export_graph`,
  `get_graph_diff`, `get_decision_confidence`, `get_project_maturity`,
  `analyze_changes`, `find_hotspots`.
- Batch 6 — Redundant / FOLD candidates:
  `record_decisions` (batch — loop single-record instead),
  `write_session_logs` (batch — same),
  `mark_decision_protected` (use
  `supersede_decision(..., do_not_revert=True)` for the same flip +
  audit trail),
  `refresh_index` (chromadb-era; `refresh_graph` is the still-active
  code-graph refresh tool),
  `get_full_roadmap` (duplicate of `get_roadmap` with a flag).

**CLI subcommands (23 → 15, –35%, batch 4b):**

- `heal`, `budget`, `agents`, `hooks`, `register`, `configure`,
  `report`, `calibrate`, `insights`. Folded into `init` / `setup` /
  `doctor` where they had real successors; deleted outright where
  they had ~zero real usage.

**Engine policies (10 → 6, –40%, batch 3):**

- `LiveStyleEnforcement`, `AIPromotionScore`, `ProactiveIntentInference`,
  `ProactiveScopeContractLock`. Default policy set:
  `BlastRadiusVeto`, `DecisionLock`, `RelevanceInject`,
  `TokenBudgetPersist`, `AntiRegression`, `PostEditGraphRefresh`.

**Per-project nudge files (6 → 1, –83%, batch 5):**

- `mcp_server/agents_md.py` (the legacy per-IDE nudge writer) + 7
  templates (`claude_md.tmpl`, `cursor_rules.mdc.tmpl`,
  `windsurfrules.tmpl`, `gemini_md.tmpl`,
  `copilot_instructions.tmpl`, `agents_md.tmpl`,
  `canonical_block.md`). The v3.0.0 `storage/agents_md_generator.py`
  generates AGENTS.md content directly from `decisions.jsonl`.

**Dead-code sweep (after audit deletions):**

- `indexer/rule_learner.py` (~250 LOC; consumed only by deleted MCP
  tools).
- 7 dead functions in `mcp_server/tools/graph.py` (~408 LOC).
- 7 dead methods in `indexer/sqlite_graph.py` (preferences +
  learned_rules + project_maturity tables stay in the schema for
  back-compat but are never written or read).
- `mcp_server/tools/learning.py::get_project_maturity` +
  `_compute_maturity_score` / `_maturity_level` / `_maturity_hint`.
- `mcp_server/engine/signals.py::SignalContext.preferences`
  (was broken — imported a non-existent symbol; v2.x would have
  crashed on first call from any consuming policy).
- `mcp_server/engine/signals.py::SignalContext.outcomes` +
  `.learned_rules` (no-op stubs after batch 3).
- 15 dead test classes across the test suite (matched to deleted
  features).

**IDE detector entries:**

- `continue.dev` and `aider` no longer in the detector output. Neither
  had a codevira-configurable integration path; their entries existed
  only as advisory listings (pure noise).

### Counts (v2.1.x → v3.0.0)

| Surface                         | v2.1.x       | v3.0.0     | Δ      |
|---------------------------------|--------------|------------|--------|
| MCP tools                       | 46           | 24         | -48%   |
| CLI subcommands                 | 23           | 15         | -35%   |
| Engine policies                 | 10           | 6          | -40%   |
| Per-project nudge files         | 6            | 1          | -83%   |
| Templates shipped in the wheel  | 7            | 0          | n/a    |
| MCP prompt library              | 5            | 1          | -80%   |
| Pipx install size               | ~450 MB      | ~83 MB     | -82%   |
| MCP server startup              | 1–3 s        | <100 ms    | -97%   |
| Tests (passing)                 | 2354         | 1870 + 72  | rebased |

### Migration notes

Most deletions have a clear successor in this file's `### Removed`
sections. Two with non-obvious mappings:

- **From `mark_decision_protected(id, True)`** →
  `supersede_decision(old_id=id, new_decision=<text>, reason=<why>,
  do_not_revert=True)`. The supersede path gives you the audit trail
  (why you flipped the flag) that the standalone tool didn't.
- **From `record_decisions(decisions=[...])`** → for d in decisions:
  `record_decision(**d)`. The audit found agents called single-record
  in practice anyway, so this is the actually-used pattern.

The `codevira uninstall` command picks up any legacy artifacts on
disk from earlier versions (per-IDE nudge files, etc.) so users
upgrading don't need to hand-clean.

For IDE detection changes: if you previously relied on codevira
configuring Claude Desktop / Antigravity / Cursor based on the
presence of a directory, you may now need to either:
(a) actually install the IDE so the binary is on PATH (or so the
    relevant config file exists), OR
(b) re-run `codevira setup --ide <name> --force` to override the
    detector and configure anyway.

The strict mode is the right default. The audit found false-positive
configurations (codevira injected into IDEs the user never installed)
were a real churn driver — silently writing config for absent apps
makes users distrust the tool.

---

## [2.2.0] — 2026-05-20 — Lean (in-repo, no chromadb, token-optimized)

> The biggest architectural change since v2.0. Decisions move from
> SQLite into git-tracked JSONL in your repo. ChromaDB / sentence-
> transformers / torch removed entirely; tree-sitter-language-pack
> (351 MB) replaced by 4 individual grammar packages (TS / JS / Go /
> Rust) totaling ~5 MB. Pipx install drops from ~450 MB (v2.1.2 with
> the full grammar stack) to ~85 MB; MCP server starts in <100ms;
> per-project disk drops from 40-80 MB to ~1-2 MB. See
> `docs/plans/v2.2.0.md` for the full plan.

### Changed (architecture)

- **Decision storage moved to `<repo>/.codevira/decisions.jsonl`** —
  human-readable, git-committed, team-shareable. Visible in `git diff`
  as one-decision-per-line. Replaces v2.1.x's `~/.codevira/projects/
  <key>/graph/graph.db` SQLite blob for decisions (the code graph
  stays in SQLite cache).
- **Sessions / preferences / learned_rules / changesets / outcomes /
  roadmap also move to `.codevira/*.jsonl`**. The `.codevira-cache/`
  dir (gitignored) holds the FTS5 index + code-graph SQLite + hash
  cache (rebuildable by `codevira sync` / `codevira index`).
- **AGENTS.md auto-generated** with hard **5 KB cap**. Marker-bounded
  (`<!-- codevira:begin -->` / `<!-- codevira:end -->`) so user-edited
  content outside is preserved byte-for-byte. Every `record_decision`
  regenerates it synchronously. Other AI tools (Copilot, Codex,
  Cursor, Gemini, Factory, Amp, Windsurf, Zed, RooCode, Jules) read
  AGENTS.md natively — codevira's decisions are now portable.

### Removed (dropped from the runtime)

- **ChromaDB + sentence-transformers + torch deleted entirely.**
  ~150 MB of dependencies gone. Pipx install ≤100 MB (gated by the
  cold-install smoke G2.5). MCP server startup <100ms (was 1-3s due
  to torch warmup).
- **tree-sitter-language-pack (351 MB, 17 grammars) replaced** with
  individual grammar packages: `tree-sitter-typescript`,
  `tree-sitter-javascript`, `tree-sitter-go`, `tree-sitter-rust`
  (~5 MB total). Long-tail languages (Java, C, C++, Ruby, PHP,
  Kotlin, Swift, Solidity, etc.) remain available via the opt-in
  extra `pip install 'codevira[all-languages]'` which re-adds the
  legacy pack. This is the single biggest contributor to the v2.2.0
  size cut.
- **`search_codebase` MCP tool removed.** AI agents grep + Read files
  natively in 2026; semantic code search was the source of 90%+ of
  v2.1.x disk usage and every major bug (issue #10 Antigravity dlopen,
  64 GB HNSW corruption, write amplification). Calling the tool now
  returns a friendly explanation pointing at grep/Read.
- **`codevira calibrate` CLI command removed.** No more semantic
  thresholds (FTS5 has no learnable thresholds; uses BM25 BM25 ranking).
- **`prewarm_embedding_model()` removed.** No model to warm.
- **`mcp_server/cli_calibrate.py`, `mcp_server/tools/_decision_embeddings.py`,
  `mcp_server/engine/policies/cross_session.py`** — all deleted.
  ~1,500 LOC of v2.1.x code gone.

### Added

- **`mcp_server/storage/`** new package:
  - `jsonl_store.py` — atomic append, file lock, monotonic IDs,
    UTF-8/emoji/CJK roundtrip
  - `fts5_index.py` — SQLite FTS5 BM25 keyword search, <50ms on
    1000-decision corpus
  - `manifest.py` — tag/file → id index in YAML
  - `digest.py` — slim per-decision records with outcome-weighted
    scoring
  - `token_estimator.py` — char-based proxy (4 chars/token); optional
    tiktoken via `CODEVIRA_TOKEN_PRECISION=exact`
  - `agents_md_generator.py` — 5 KB-capped AGENTS.md regen with
    marker preservation
  - `decisions_store.py`, `sessions_store.py` — high-level facades
  - `paths.py` — single source of truth for `.codevira/` paths
- **`mcp_server/engine/policies/relevance_inject.py`** — replaces
  `cross_session.py`. Token-bounded injection:
  - **Off-topic prompt → 0 tokens** (no `additionalContext` at all)
  - **On-topic prompt → ≤600 tokens, ≤3 decisions**
  - Scoring: tag (0.4) + file (0.4) + FTS5 (0.2) × outcome_weight
  - Cache-stable output (sorted IDs, no timestamps,
    `<codevira-context cache_key="...">` wrapper)
  - Config via `.codevira/config.yaml` or `CODEVIRA_INJECT_*` env vars
- **`codevira sync`** CLI command — regenerate manifest + digest +
  FTS5 + AGENTS.md from `decisions.jsonl`. Manual / recovery path
  (every record_decision triggers regen synchronously).

### Backwards compatibility

- **No migration from v2.1.x.** Per the v2.2.0 plan: clean break.
  Users `codevira init` on each project to scaffold `.codevira/`.
  v2.1.x continues to exist on PyPI for users who don't upgrade.
  Optional `codevira archive-legacy` preserves v2.1.x decisions as a
  read-only reference.
- **Decision IDs change from int (`1`, `2`) to string (`D000001`,
  `D000002`).** Tools that round-trip IDs as opaque values continue
  to work. Code that hardcodes int IDs needs updating.
- **`check_conflict` MCP tool semantics shifted from semantic to
  Jaccard text similarity** (FTS5 candidate pool + Jaccard token-set).
  Threshold tuned conservatively (0.60).

### Tests

- 141 new tests across `tests/storage/` and `tests/engine/test_relevance_inject.py`
- Existing integration suite (`tests/integration/test_mcp_roundtrip.py`)
  passes 13/14 against new backend (the 14th is a chromadb-availability
  test, skipped permanently now)

### Removed — legacy v2.1.x compatibility paths (no carryover users)

Once the v2.1.x user base dropped to zero (per maintainer's
2026-05-22 directive: "no users; go fresh"), the defensive
SQLiteGraph fallback branches added during Phase B's incremental
migration became dead weight. Removed:

- **`build_timeline(conn=...)` SQL backend** — `build_timeline()` is
  now JSONL-only; the `conn` parameter is gone. Resource handler,
  CLI replay, and tests all read from `.codevira/{decisions,
  outcomes, sessions}.jsonl` exclusively. Public API simplified.
- **`SignalContext.search_decisions` graph.db fallback** — JSONL FTS5
  is the only backend; the legacy `graph.search_decisions()` branch
  is gone. Returns `[]` cleanly when `.codevira/` isn't initialised.
- **`treesitter_parser._load_parser_for` legacy pack fallback** —
  unsupported languages now raise ValueError immediately with an
  actionable message. The `[all-languages]` opt-in extra is gone.
  v2.3.0 may re-introduce specific long-tail grammars as individual
  deps if real demand emerges.
- **Ported tests** that exercised the SQL path (test_decision_replay,
  test_qa_round_week10/13, test_v2_release_candidate, test_cli_replay)
  to use the JSONL planter helper (`decisions_store.record` +
  `jsonl_store.append(outcomes_path, ...)`). Test count unchanged at
  2,514 passes.

### Fixed — cross-tool wedge gaps (post-Phase-G completeness)

The cross-tool universality e2e tests surfaced several read paths
that Phase B's "tool surface repointed at JSONL" pass missed. All
fixed in the same release:

- **`SignalContext.search_decisions`** now reads via
  `decisions_store.search()` (FTS5 over JSONL) when `.codevira/` is
  initialized. The legacy `SQLiteGraph.search_decisions()` is kept
  as a fallback for v2.1.x projects.
- **`codevira replay` CLI + `codevira://decisions` MCP resource**
  now read from `.codevira/decisions.jsonl` + `.codevira/outcomes.jsonl`
  + `.codevira/sessions.jsonl`. Both surface decisions recorded via
  `record_decision` immediately, with outcome counts aggregated from
  `outcomes.jsonl` (kept/modified/reverted). SQLiteGraph fallback
  preserved for v2.1.x.
- **FTS5 index now indexes `file_path`** (BM25 weight 0.8) so search
  queries like `"retries"` match decisions whose only reference to
  the term is in the file path. Existing FTS5 caches without the new
  column are detected and auto-dropped + rebuilt on the next search.
- **FTS5 `_sanitize_fts_query` now OR-joins terms** with stopword +
  short-token stripping. The previous implicit-AND turned every
  multi-word prompt into an over-strict phrase query — e.g. asking
  "What did we decide about bcrypt for password hashing?" missed the
  decision "use bcrypt over argon2" because "password" and "hashing"
  aren't in the stored text. The off-topic 0-token gate
  (`relevance_min_score=0.10`) still suppresses irrelevant matches.
- **`decisions_store.record` and `record_many` now append
  `digest.jsonl` incrementally**. Previously digest was only
  regenerated via `codevira sync` / `rebuild_indexes()`, so the
  relevance-inject policy showed `(decision summary unavailable —
  try codevira sync)` for decisions recorded since the last sync.

## [2.1.2] — 2026-05-19 — Trust recovery + QoL

Trust-recovery release based on **four independent field-test reports** that
converged on "trust" as the gap (not capability). Full plan:
[docs/plans/v2.1.2.md](docs/plans/v2.1.2.md).

### Added — Smart similarity threshold (Item 1)

- `search_decisions` now applies a per-project, self-calibrating similarity
  threshold before RRF fusion. Gibberish queries (`"zzzzzz xqzv9"`,
  `"how to make a cake"`, `""`) return zero results with
  `retrieval: "semantic-no-results-above-threshold"` instead of the
  v2.1.1 regression where they surfaced the "least bad" matches.
- New `codevira calibrate` CLI command for manual threshold re-fit.
  Auto-recalibration runs in a daemon thread every ~10 decisions added.
- Per-project `<data_dir>/calibration.json` (search threshold + hook
  threshold + positive-sample count + ISO timestamp).
- Cross-session hook injection (`CrossSessionConsistency`) applies the
  stricter `hook` threshold (search − 0.10). Commit-message-shaped
  prompts (`feat(api):` / `fix:` / etc.) skipped entirely.

### Added — Honest cleanup (Item 3)

- `codevira reset --vectors / --graph / --all` — destructive operations
  split out of `codevira heal` (whose name implied fix-in-place).
- Auto-export of decisions + outcomes + preferences + learned_rules to
  `<data_dir>/exports/<ts>-pre-<target>.json` BEFORE any wipe of `graph/`.
  Pass `--no-backup` to skip.
- Typed confirmation: user must type `reset` / `graph` / `vectors` /
  `all` (not just `y`) to proceed. `--yes` skips for scripts.
- `codevira heal --vectors / --graph / --all` deprecation cycle:
  forwards to `cmd_reset` with a one-time warning. Removal planned v2.2.
- New `codevira export decisions [--format json|sql] [--out PATH]`
  standalone backup command. Closes Report 1 §7 gap.
- New `confirm_typed(...)` helper in `_prompts.py`.

### Added — Proactive correctness

- **Item 20**: `check_conflict(decision_text, file_path?)` MCP tool detects
  duplicates and conflicts vs `do_not_revert=True` decisions. Uses Item 1's
  calibrated threshold. `record_decision` runs it automatically pre-write
  and surfaces `_conflict_warning` in the response (suppressible with
  `force=True`).
- **Item 26**: `supersede_decision(old_id, new_decision, reason)` retires
  a prior decision with auditable history. Schema auto-migrates with
  `is_superseded INTEGER + superseded_by INTEGER`. `list_decisions` filters
  superseded rows by default; `include_superseded=True` opts back in.

### Added — Enumeration + filtering

- **Item 11**: `list_decisions(limit, since_date, file_pattern,
  protected_only, session_id, tags, include_superseded, full)` MCP tool.
  Closes Report 3 "remembers but can't list" gap.
- **Item 27 (partial)**: `tags=[...]` on `record_decision`; `list_tags()`
  MCP tool; tag filter on `list_decisions`. `decision_tags` table
  auto-migrated.
- **Item 25**: `since="YYYY-MM-DD"` (or ISO 8601) filter on
  `search_decisions`, `get_history`, `get_session_context`. SQL-layer
  for BM25, post-filter for semantic results.

### Added — Batch APIs (Items 23 + 24)

- `record_decisions([...])` and `write_session_logs([...])` cut
  memory-dump sessions from ~26 separate round trips to 1. Returns
  `{count, recorded:[ids], errors:[{idx, error}]}` with per-item
  partial-failure surfacing.

### Added — Trust + correctness fixes

- **Item 2**: `get_node` / `get_impact` / `query_graph` / `update_node`
  return `not_indexed: True` + null counts instead of misleading 0 for
  un-indexed paths.
- **Item 4**: New `PostEditGraphRefresh` policy refreshes graph nodes in
  a daemon thread after Edit/Write/MultiEdit so subsequent
  `get_node` / `get_impact` calls see fresh data.
- **Item 9**: `global_db.get_rules()` strict-language match by default
  (was `language = ? OR language IS NULL`). Prevents Go-project rules
  with NULL language from leaking into Python projects. Pass
  `strict_language=False` for legacy behavior.
- **Item 17**: Rule extractor noise filter — stopword filter + minimum
  content-density gate + substring suppression in `_find_common_phrases`.
  Pre-code projects (0 indexed source files) skip
  `_infer_decision_pattern_rules` entirely.
- **Item 18**: `add_phase()` silently replaces the bootstrap
  "Getting Started" placeholder when called with the SAME number (and
  the placeholder is pristine — status=pending, no changesets, default
  description).
- **Item 19**: Regression test for `file_path` serialization round-trip
  through `get_session_context`'s `recent_decisions`.
- **Item 22**: `write_session_log` / `log_session` auto-suffix
  `session_id` on content collision (was: silent `INSERT OR REPLACE`).
  Same id + same summary remains idempotent; different summary returns
  the new suffixed id with `collision_resolved: True`.
- **Item 33**: Hook commit-message pre-filter suppresses injection on
  prompts matching `^(feat|fix|chore|docs|refactor|test|style|perf|build|ci|revert)(\(.*\))?:`.

### Added — Roadmap workflow

- **Item 10**: `complete_phase(backfill=True, completed_at='YYYY-MM-DD')`
  for retroactive phase completion (current / upcoming / synthetic
  cases).
- **Item 12**: `complete_phase(git_ref="...")` links a commit sha or PR
  reference to the completion entry.
- **Item 29**: `bulk_import_phases([...])` for adopting codevira on a
  project that already shipped N phases in git. Idempotent.

### Added — QoL

- **Item 5**: `do_not_revert` int→bool coercion at SQLite read boundary
  (`search_decisions`, missing-rows fetch path). API contract now
  matches schema.
- **Item 6**: Smart truncation in `top_signals.rules` (word-boundary +
  path-aware, 160-char limit).
- **Item 7**: `summary` derived from first 80 chars of decision text
  instead of `"ad-hoc record_decision"` placeholder.
- **Item 8**: `get_session_context` returns `confidence_note` instead of
  `confidence=null` on fresh projects.
- **Item 28**: `summary_only=True` mode on `search_decisions` returns
  id + summary + score + do_not_revert only — ~70% smaller payload for
  AI triage queries.
- **Item 30**: `record_decision` input-coerced echo — when
  `do_not_revert` is passed as a non-bool (int 1, string "true"),
  response carries `_input_coerced_warning`.
- **Item 31**: Bundled non-Python playbooks (TypeScript / Go / generic)
  in `mcp_server/data/rules/coding-standards-<lang>.md`. Auto-selected
  by detected project language. Closes Report 1 §3.5.
- **Items 13 + 14**: `clean --orphans` catches bare global.db rows (no
  data dir + path missing on disk). `clean --ghosts` catches truly-
  empty data dirs (<10 KB, status='stale').

### Added — Plan + governance (Item 16)

- `docs/plans/v2.1.2.md` mirrors the master plan (33 items + 4 deferred
  v2.2-class items). Establishes release-planning discipline: every
  vX.Y.Z release with 3+ items gets its own `docs/plans/` doc.
- `ROADMAP.md` v2.1.2 section.
- `CONTRIBUTING.md` Release planning + Documentation discipline.

### Fixed

- **Item 21**: Multi-language `get_signature` / `get_code` confirmed
  working in v2.1.1 (15+ languages via tree-sitter-language-pack). No
  new code needed; doc fix only.
- **Item 32**: All 42 pre-existing mypy errors cleared via real fixes
  (type narrowing, missing imports, `Counter` / `dict[str, Any]`
  annotations, AST isinstance gating) and targeted
  `# type: ignore[code]` for invariant pre-existing patterns. mypy is
  now a hard pre-commit gate.

### Late additions (caught by post-tag smoke testing)

These three patches landed AFTER the initial v2.1.2 release commit but
BEFORE shipping the wheel. They're all part of the v2.1.2 line:

- **bulk_import_phases placeholder fix**: importing `phase=1` on a
  fresh project was silently SKIPPING phase 1 because the bootstrap
  "Getting Started" placeholder occupies that number. Adopters
  migrating multi-phase git history (Report 3 #5 — the exact use case
  Item 29 exists for) would hit this. Fixed by applying Item 18's
  placeholder-recognition logic to bulk_import too.
- **calibrate doc range fix**: `codevira calibrate --help` said
  "Clamped to [0.20, 0.55]" but actual code clamps to [0.35, 0.80]
  (the empirically-tuned values from Item 1 after measuring
  all-MiniLM-L6-v2's distance distribution on real query/decision
  pairs). Doc string corrected.
- **Issue #10 — Antigravity sandbox + torch dlopen**: graceful
  degradation across 3 tiers. (1) Removed `prewarm_embedding_model()`
  from MCP server startup — torch loads lazily on first
  `search_codebase` / `search_decisions` call. MCP `initialize` and
  `tools/list` complete instantly without touching torch. All
  non-search tools work in Antigravity. (2) `_decisions_collection_or_none()`
  traps `OSError` (macOS dlopen errors arrive as OSError, not
  ImportError) and surfaces `_semantic_warning` in `search_decisions`
  responses with a clear explanation + issue link.
  (3) `docs/troubleshooting/antigravity.md` documents the root cause
  and four user-side workarounds. Closes
  [#10](https://github.com/sachinshelke/codevira/issues/10).

### Tests

- 2401/2401 unit tests pass + 4/4 e2e cross-tool universality.
- Replaced: `test_log_session_replaces_on_duplicate` → idempotent +
  auto-suffix variants (Item 22).
- Renamed: `test_8_evaluation_under_5ms_p95` → `_50ms_p95` (semantic
  gate is inherently slower than BM25-only).
- Updated: all `test_default_heroes_*` / `test_*_default_policies_*`
  acceptance tests to expect `post_edit_graph_refresh` in the default
  set; `test_dispatch_complete_phase` (×2) + `test_dispatch_get_history`
  for new kwarg defaults.
- New positive tests: `test_get_node_not_indexed`,
  `test_get_impact_not_indexed`,
  `test_gibberish_query_returns_zero_above_threshold`,
  `test_session_context_recent_decisions_preserve_file_path`,
  `test_add_phase_replaces_pristine_placeholder`,
  `test_log_session_idempotent_on_same_content`,
  `test_log_session_auto_suffixes_on_different_content`,
  `test_language_filter_strict_excludes_null_language`,
  `test_language_filter_loose_includes_null_language`.

### Deferred to v2.1.3 / v2.2

- Full README rewrite with animated 60-second demo GIF (Item 15) — pair
  with v2.2 launch / benchmark publishing once benchmark suite ships.
- Bundled `coding-standards-<lang>.md` for Rust / Java / etc. — extend
  the per-language playbook system as adopters request.

## [2.1.1] — 2026-05-17 — Hybrid decision search

### Added
- **Hybrid search for `search_decisions`** (BM25 + ChromaDB semantic + RRF fusion).
  Closes the UDAP-benchmark gap: queries like `"DDD architecture layer"` or
  `"codevira backfill"` that returned 0 hits in v2.0/v2.1.0 now surface the
  right decisions via semantic recall. Response includes a `retrieval` field
  indicating which path contributed (hybrid / keyword / semantic).
- **`codevira heal --decisions`** — non-destructive backfill embedding all
  existing decisions into the semantic index. Run once after upgrading from
  v2.0/v2.1.0 to pick up hybrid recall on pre-existing decision history.
  Idempotent (upsert pattern).
- **`mcp_server/tools/_decision_embeddings.py`** — new helper module:
  embed_decision, semantic_search_decisions, rrf_merge, backfill_all_decisions.
  P9 graceful degradation throughout — chromadb failures never block SQL
  writes or BM25 reads.

### Tests
- `tests/test_decision_embeddings.py` — 15 new regression tests covering
  RRF math, graceful-degradation paths, and the explicit benchmark queries.

## [2.1.0] — 2026-05-17 — Reliability hardening + Pillar 3 discipline scaffold

### Added — Pillar 3: AI development discipline scaffold (2026-05-16)

The codevira repo now ships its own discipline scaffold — the same
pattern that will be exposed as `codevira discipline install` in
v2.2. This is the reference implementation, eaten as dog food.

- **`.claude/skills/`** — 4 SKILL.md files: `development-discipline`,
  `open-source-quality`, `release-readiness`, `epistemic-honesty`.
- **`.claude/hooks/pre-release-block.sh`** — PreToolUse hard wall.
  Refuses `twine upload`, `gh release ... --draft=false`,
  `pipx publish`, etc. unless `.release-evidence/<version>.json`
  shows G1–G5 pass. Bypass via `CODEVIRA_RELEASE_OVERRIDE=1`.
- **`Makefile`** — 12 targets including `release-verify-version`,
  `release-gauntlet`, `release-build`, `release-dry-run`,
  `release-publish`, `release-smoke`, `release-full`.
- **`.pre-commit-config.yaml`** — ruff lint+format, mypy, hygiene.
- **`tests/e2e/test_first_contact.py`** + 4 fixtures (docs_only,
  code_only_python, polyglot, monorepo). G2 gate.
- **`.github/workflows/{ci,release-gate}.yml`** — CI hard wall.
- **`codevira.discipline.yaml`** — central scaffold config.
- **`scripts/check_real_ide_smoke.sh`** — G3 stub.
- **`docs/release-process.md`** — step-by-step foolproof release.

### Planned for v2.1

See [ROADMAP.md](ROADMAP.md#-v21--new-user-first-contact--reliability-hardening).

- **Reliability hardening (23 bugs A–O)** — silent-failure elimination
  surfaced by the discipline-scaffold e2e fixtures.
- **Hybrid search (BM25 + semantic + rerank)** — natural-language
  decision search.
- **Decision deduplication** (ADD/UPDATE/NOOP) + audit trail.
- **Conditional hook injection** — kill the always-on token tax.
- **Multi-language `get_signature` / `get_code`** — wire tree-sitter.
- **`record_decisions_batch` API** — compress protocol overhead.
- **CLI naming clarity** — `init` / `setup` / `register` / `configure`
  canonical hierarchy.

---

## [2.0.0] — 2026-05-14 — First public 2.0 release

The 2.0 release moves codevira from "memory layer for one developer in one IDE" to
"active guardian for every AI coding tool you use, on every project, on your local
machine." Five internal iterations (rc1..rc5 in dev tags) plus a same-day public
release-candidate cycle (`2.0.0rc1`) of dogfood + audit + product-credibility
work consolidate into 2.0.0. **Full changelog: [RELEASE_NOTES.md](RELEASE_NOTES.md).**

### Added

- **All 10 hero policies** — active guardian engine intercepts every AI tool
  call (Edit, Write, prompt submit, session start) and routes through
  registered policies (Decision Lock, Anti-Regression, Scope Contract,
  Blast-Radius Veto, Cross-Session Consistency, Token Budget, Live Style
  Enforcement, Decision Replay, Proactive Intent Inference, AI Promotion
  Score).
- **`codevira setup`** — one-prompt installer that detects every AI tool
  on the machine (Claude Code, Cursor, Windsurf, Antigravity, OpenAI Codex,
  GitHub Copilot, Continue.dev, Aider) and configures all of them at once.
- **`codevira projects`** — canonical inventory with `tracked / ghost /
  orphan / stale` classification (`--json` for scripting; `--ghosts-only`
  pairs with `clean --ghosts`).
- **`codevira hooks list / uninstall`** — admin commands for Claude Code
  lifecycle hooks; surgical install + clean removal.
- **`codevira clean --ghosts`** — surgical removal of incomplete project
  data dirs without touching tracked projects.
- **`codevira init --single-language`** — opt-out flag for the new
  index-everything default.
- **`codevira engine` subcommand** — internal hook dispatcher; surfaces in
  `--help` so the lifecycle hooks can call it.
- **4 new doctor checks** — `claude_mcp_visibility`, `codeindex_freshness`,
  `semantic_search_health`, `ghost_projects` (total 14 per run).
- **Per-project config opt-out for cross-session injection** —
  `.codevira/config.yaml: project: { cross_session_mode: off }` disables
  the per-prompt context block without touching env vars.

### Changed

- **`codevira init` default** — indexes every common source/config/docs
  extension (~75 total: `.py`, `.ts`, `.go`, `.yaml`, `.toml`, `.md`,
  `.html`, `.sql`, `.proto`, …) instead of narrowing to one language.
- **`codevira agents` default** — renders nudge files for **detected** IDEs
  only; `--ide=all` opt-in for the legacy "render for every supported IDE"
  behavior.
- **`codevira doctor`** — now genuinely read-only; snapshots the projects
  dir at entry and removes any new dirs at exit.
- **`search_codebase`** — graceful structural fallback (filename + symbol
  substring) when the semantic index is unavailable, with the correct
  `fix_command` instead of a misleading "reinstall codevira" hint.
- **`get_node` / `get_impact` / `query_graph`** — three-case error
  differentiation: "no graph DB" / "graph empty" / "file not in populated
  graph", each with its own `fix_command`.
- **`get_decision_confidence`** — exposes `decisions_in_db_total` and
  `decisions_eligible_for_outcomes` plus a four-state interpretation so
  users understand WHY their `total_decisions` may be zero. Outcome
  tracker also classifies file-less decisions via mention-extraction.
- **Playbooks** — project-scoped first
  (`<data_dir>/playbooks/` or `<project>/.codevira/playbooks/`); bundled
  Python defaults are skipped with a clear warning when project language
  ≠ Python.
- **`register_project`** uses `ON CONFLICT … COALESCE(excluded.git_remote,
  projects.git_remote)` — subsequent registrations can't silently clear
  the `git_remote` column.
- **Auto-init self-heal** runs SYNCHRONOUSLY in the calling thread of every
  CLI invocation — daemon thread death no longer leaves ghost data dirs.
- **Default install** includes ChromaDB + sentence-transformers (no
  `[search]` extra needed for semantic search).
- **README "92% reduction" claim** qualified with honest scope, per-prompt
  cost, and amortization curve.
- **`register` deprecation** now names the removal version (v2.1).

### Fixed

- macOS Apple Silicon **fork-safety segfault on first `codevira index`**
  (auto-applied at indexer import).
- **Setup interactive prompt** silent-fail on unexpected input — replaced
  with a shared `_prompts.confirm` helper that retries, flushes stdout,
  and handles `KeyboardInterrupt` cleanly.
- Three **`status --global` UI typos** that always rendered 0/0/0
  regardless of actual `global.db` state.
- Four **FK race conditions** in the watcher pipeline.
- **Python `None` leaked into argparse choices** for `agents --ide` and
  `budget` positional.
- Several **silent argument clamps** in `replay --since`, `insights --since`,
  and `insights --top` now print visible warnings.

### Tests

- 2395 / 2395 passing (deterministic).
- ~1091 net new tests since v1.8.0 (mostly from the v2.0 hero policies +
  audit-driven regression coverage).

### Note on internal v1.8.1 + 2.0.0rc1

A v1.8.1 production hotfix existed in dev tags but was never published to
PyPI; its fixes are folded into 2.0.0. A `2.0.0rc1` was briefly published
on PyPI (2026-05-14) as a same-day public release candidate; the code is
identical to 2.0.0. Anyone who installed `codevira==2.0.0rc1` can
`pipx install --upgrade codevira` to move to 2.0.0 final.

---

## [Original v1.9 plan, deferred]

- **Interactive checkbox UI for `codevira configure`**. The current
  prompt asks users to type comma-separated indices ("1,3,5") into a
  numbered list — fine for 3–5 items, awkward for 15+. v1.9 will add
  arrow-key navigation + space-to-toggle multi-select, matching the
  UX of `npm create vite`, `gh repo create`, etc.

  **Design (opt-in dependency):**
  - Default install (`pip install codevira`) keeps the current numbered
    prompt — zero new dependencies, zero new failure modes.
  - `pip install codevira[ui]` pulls `questionary` (~3 MB). When
    importable AND `sys.stdin.isatty()` AND `os.environ.get("TERM")
    != "dumb"`, `prompt_multi_select` switches to the checkbox UI.
  - `--dirs` and `--extensions` flags continue to work for both paths
    (CI / scripts / non-interactive use).

  **Why deferred from v1.8.1:** v1.8.1 is a pure crash hotfix; mixing
  in a UX feature would slow the release and complicate testing. The
  numbered prompt has shipped since v1.8.0 and works fine — this is
  polish, not a fix.

  **Implementation notes for whoever picks this up:**
  - Site: `mcp_server/cli_configure.py:prompt_multi_select` (line ~176)
  - Add `[ui]` extra in `pyproject.toml` with `questionary>=2.0`
  - TTY detection already exists (`NonInteractiveError` raised on
    `not sys.stdin.isatty()`); extend it to also branch on
    questionary availability
  - Test surface: split into two test classes — one mocks `input()`
    (current behavior), one mocks `questionary.checkbox()`. Skip the
    questionary tests when not installed.
  - Accessibility: keep the numbered prompt for screen-reader users;
    document `CODEVIRA_DISABLE_TUI=1` env var as the override.
  - No schema changes, no public-API changes.

### Other v1.9 candidates (no design yet)

- Watcher restart circuit breaker (deferred from v1.8.1 — see "Out of
  scope" below).
- Refactor `_enable_wal_with_retry` into a shared `indexer/_sqlite_util.py`
  (deferred from v1.8.1).
- Watcher hot-reload of `config.yaml` on disk changes.
- `crash_logger` size cap or rotation (currently grows unbounded).

---

## [1.8.1] — 2026-05-02 — Production Hotfix from Real-World Crash Logs

Pure bug-fix release. No new features, no schema changes, no public-API
changes. Motivated by a real production failure on the maintainer's
machine: **43 crashes in 70 minutes** logged by `crash_logger` between
07:37 and 08:47 on 2026-04-24, all under
`WHERE: background watcher: incremental reindex`.

Breakdown:
- **41 × `InterruptedError` (EINTR, errno 4)** in
  `_get_changed_files`'s rglob walk, all walking
  `~/Library/Group Containers/...` (WhatsApp, Office, etc.) and
  `~/Library/Containers/...` (TextEdit, mediaanalysisd, …).
- **2 × `OperationalError("database is locked")`** in
  `SQLiteGraph.add_symbol` and `remove_symbols_for_file`.

Root cause: a rogue project data dir with
`metadata.json.original_path = "/Users/sachin"` (the user's `$HOME`).
`auto_detect_project` saw `Library`, `Downloads`, `Documents`, `go` as
"subdirs", and the watcher then walked huge unrelated trees. v1.8.0's
bootstrap (`cmd_configure`, `auto_init`) didn't refuse `$HOME`, and
neither did `cmd_init`.

### Fixed

- **Refuse `$HOME` and system top-levels as a project root** (the
  critical fix — eliminates 41 of the 43 production crashes by
  preventing the rogue project from forming). New helper
  `mcp_server.paths.is_invalid_project_root()` rejects `$HOME`, `/`,
  `/Users`, `/home`, `/tmp`, `/private/tmp`, `/var`, `/private/var`,
  `/etc`, `/opt` (plus the macOS-resolved `/private/etc` and
  `/System/Volumes/Data/home` forms). Wired into TEN distinct sites
  covering every state-creating path the codebase exposes:
  - **CLI entry points (6):** `cmd_configure`, `cmd_init`, `cmd_index`,
    `cmd_register`, `cmd_serve` (refuses both regular serve AND
    `--install-service`; `--uninstall-service` is exempt so users can
    always remove old launchd plists), `auto_init._run_background_init`.
  - **MCP server entry points (2):** `mcp_server.server.main()` (stdio
    transport) and `mcp_server.http_server.run_http_server()` (HTTP
    transport). Both are reachable directly via `python -m`, not just
    through the CLI.
  - **Direct module entry (1):** `indexer.index_codebase.__main__`
    (`python -m indexer.index_codebase --full | --watch | (default)`)
    — this is a separate CLI surface from the `codevira` binary;
    pre-revalidation it bypassed `cli.cmd_index`'s guard entirely.
    `--status` is exempt (read-only, bails on missing graph.db).
  - **Defense-in-depth (1):** `indexer.index_codebase.start_background_watcher`
    refuses to start the watcher even if a programmatic caller bypasses
    every entry-point guard above. Returns `None`; both `cmd_watch` and
    `server.main` handle `None` correctly.

  The `server.main()` and `run_http_server` guards are the most critical
  — without them, a user upgrading from v1.8.0 *without* first running
  `clean --orphans` would still hit the original crash mode: their
  leftover rogue `config.yaml` would drive `start_background_watcher`
  into walking `~/Library/Group Containers/...`, which is exactly where
  the 41 production `InterruptedError` crashes came from. The
  `start_background_watcher` defense-in-depth guard is a belt-and-braces
  fallback — even if all entry-point guards regressed, the watcher
  itself cannot start with an invalid project root.

  `cmd_index`, `cmd_register`, `cmd_serve --install-service` close
  defense-in-depth holes that pre-revalidation could have leaked state
  on disk: silent dead-weight `mkdir` of
  `~/.codevira/projects/<HOME_slug>/{graph,codeindex}/`, IDE configs
  pinned to broken paths, and persistent launchd plists pointing at
  `$HOME`. Pre-release revalidation across three rounds walked every
  CLI sub-command, the stdio/HTTP server entry, the launchd
  `--install-service` path, the `start_background_watcher` direct call
  path, and the production-replay scenario (synthetic v1.8.0 leftover
  rogue + `codevira` from `$HOME`). All paths refuse cleanly with zero
  new crashes; legitimate projects untouched.

  `auto_init` sets `_progress["status"] = "error"` so the MCP server
  stops looping on retries.

- **`SQLiteGraph` WAL with retry — port of the v1.8.0 GlobalDB fix**
  (eliminates the 2 of 43 `database is locked` crashes). v1.8.0 fixed
  the same race for `GlobalDB` after round 3 of binocular review;
  `SQLiteGraph` was missed. `__init__` now opens with `timeout=30`,
  enables WAL via the same retry loop pattern, and sets
  `PRAGMA busy_timeout=30000` for subsequent writes.

- **`_get_changed_files` and `cmd_full_rebuild` rglob loops tolerate
  `OSError`** (defense-in-depth — even on legitimate projects,
  transient `EINTR`, `PermissionError`, or "directory changed during
  iteration" should not kill the whole reindex). Per-watch-dir scope
  matches `watchdog.Observer`'s thread-per-watch model: the
  microsecond-spaced parallel-thread crashes (3 within 6μs at
  08:15:29 and 08:26:04 in the production log) confirm this is the
  right granularity. `InterruptedError` is a subclass of `OSError`, so
  the broader catch covers EINTR plus other transient walk failures.

### Added

- **`codevira clean --orphans`** — recovery path for users already hit
  by the `$HOME`-bootstrap bug on v1.8.0. Walks
  `~/.codevira/projects/*/metadata.json`; for each entry whose
  `original_path` is rejected by `is_invalid_project_root()` OR no
  longer exists on disk, removes the data dir and deletes the matching
  row from `~/.codevira/global.db`. Reuses the existing `--dry-run`
  and `-y/--yes` flags. Without this, affected users would need to
  `rm -rf` and run raw sqlite by hand.

- **Denylist macOS/Linux/cloud-sync user-data dirs in
  `auto_detect_project`** (defense-in-depth). `_SKIP_DIRS` extended
  with `Library`, `Downloads`, `Music`, `Movies`, `Pictures`,
  `Desktop`, `Public`, `Applications`, `Videos`, `Templates`, plus
  cloud-sync top-levels (`Dropbox`, `iCloud Drive`, `OneDrive`,
  `Google Drive`, `Box`). Even if `is_invalid_project_root` somehow
  misses (e.g. a user passes `--project-dir` to a `$HOME`-shaped
  layout), these never show up in `watched_dirs`. A user who
  legitimately has a project named e.g. `Library` can still pass
  `codevira configure --dirs Library` to opt in.

### Out of scope (deferred to v1.9)

- **Watcher restart circuit breaker.** Crash log shows ~60s gaps
  between EINTR crashes — no backoff. Adding a circuit breaker is real
  design work; the rglob `OSError` tolerance closes the immediate
  hole.
- **Refactoring `_enable_wal_with_retry` to a shared util.** 25 lines
  of duplication for one patch cycle is the right call; touching
  `GlobalDB`'s tested-in-v1.8.0 code is higher risk.
- **`crash_logger` size cap or rotation.** Log file is ~97KB now; will
  grow unbounded over time. Out of scope for hotfix; flagged for v1.9.

---

## [1.8.0] — 2026-04-23 — Memory Sharpening + Config UX

Three internal improvements that make the memory we already capture **sharper**,
without making it heavier. Zero new MCP tools. Zero new tables. The public API
shape changes only one thing: `get_session_context()` gains a `focus_source`
field (~10 tokens, additive, backwards-compatible).

The problem this release solves:
- `get_session_context()` returned the 3 newest decisions by timestamp —
  regardless of whether they had anything to do with the current task.
- `search_decisions()` ordered purely by recency — a `file_path` match
  was no better than a match buried in an unrelated session summary.
- `log_session()` inserted every decision unconditionally — a day of
  iterative agent work logged the same intent 5+ times.

### Fixed

- **MCP `serverInfo.version` reported the MCP library version, not codevira's**
  (pre-existing bug, surfaced during v1.8 install verification on Python
  3.13). `Server("codevira")` was constructed without a `version=` argument,
  so the framework defaulted to its own pip-package version (e.g. `1.27.0`)
  in the JSON-RPC `initialize` handshake response. Clients use this field
  for telemetry and version gating, so the wrong value misled them.
  One-line fix: `Server("codevira", version=__version__)`.
- **`get_session_context()` read the wrong dict key** (pre-existing bug).
  `list_open_changesets()` returns `{"open_changesets": [...], ...}`, but
  `get_session_context` looked for `"changesets"`. The `open_changesets`
  field in the session-context response was **always empty** in production.
  Tests didn't catch it because mocks used the same wrong key.

- **`GlobalDB` concurrent-open race condition** (pre-existing bug — latent
  since v1.6's centralized storage introduced shared `~/.codevira/global.db`).
  `PRAGMA journal_mode=WAL` requires an exclusive lock and — unlike normal
  SQL — does NOT honour `sqlite3`'s `busy_timeout`. When multiple processes
  or threads opened the same fresh database concurrently (e.g. several
  projects' first-ever `codevira register` running in parallel, or the
  `global_sync` background export racing the MCP server thread), one or
  more would raise `OperationalError('database is locked')` and silently
  fail to register. The test `test_concurrent_access_from_threads` was
  flaky at 60% failure rate, hinting at the real issue. Fixed with WAL-
  enable retry loop + short-circuit when WAL is already active. Stability
  verified at 20/20 passes across 20 test runs.

### Changed

- **Focus-weighted `recent_decisions` in `get_session_context()`**. Instead
  of chronological "newest 3", decisions are now ranked by what the agent
  is currently focused on:
  1. Open changeset with `files_pending` → focus = first file path of the
     most-recently-created changeset.
  2. Strong `current_phase.next_action` signal → focus = extracted keywords
     (rejects short or stop-list-only actions like "continue work").
  3. Otherwise → chronological fallback (unchanged behaviour).
  If focus returns fewer than 3, the list pads with `get_recent_decisions()`.
  New response field `focus_source` (`"open_changeset:<id>"`, `"next_action"`,
  or `null`) lets the agent see *why* it got these decisions.

- **Smarter `search_decisions()` ranking**. SQL now adds `file_path` to both
  the WHERE clause and a CASE-based ORDER BY:
  `file_path match (0) > decision text (1) > context (2) > summary-only (3)`,
  then newest first within each tier. Searching for `"src/auth.py"` now
  surfaces file-path matches even when the decision text doesn't mention
  the path.

- **Decision dedup on write**. `log_session()` now skips a new decision
  if it has a `file_path` and its token-set overlaps ≥ 80% with any of
  the 5 most recent decisions for that same file. The session row is
  always created; only redundant *decisions* are dropped. Short
  decisions (< 3 tokens) and decisions without `file_path` are always
  inserted.

### Added

- `focus_source` field on `get_session_context()` response (≈10 tokens).
- `mcp_server.tools.learning._infer_focus()` — pure helper, module-private.
- `indexer.sqlite_graph._is_duplicate()` — pure token-overlap helper,
  module-private, independently testable.
- **`codevira configure`** — new CLI subcommand. Scans your project
  (gitignore-aware via existing `discover_source_files()`), shows discovered
  directories and file extensions with counts, lets you pick via a numbered-
  list prompt, writes the choices back to `.codevira/config.yaml`, and offers
  to rebuild the index. Non-interactive:
  `codevira configure --dirs src,lib --extensions .py,.ts --no-reindex`.
  Solves the AgentStore-style "0 chunks indexed" case where
  `auto_detect_project()` mis-guesses a monorepo layout.
  When `config.yaml` is missing (normal state after `codevira register` but
  before the first MCP tool call), `configure` auto-bootstraps it in full
  parity with `auto_init`'s first-init path: writes `metadata.json` (rename-
  resilient lookup via `git_remote`) and registers the project in
  `~/.codevira/global.db` for cross-project intelligence. Missing these on
  earlier drafts would have left the project invisible to rename-resilient
  path lookup and absent from global memory until the first session log.
- **Zero-chunks safety hint at index time.** When `codevira index --full` or
  `codevira index` (incremental, project-wide) matches no files against your
  `watched_dirs` + `file_extensions`, the indexer now prints a one-line
  remedy pointing at `codevira configure`. Output goes to **stderr** (not
  stdout) so the hint never leaks into the MCP JSON-RPC wire when
  `start_background_full_index` runs during auto_init inside the MCP server
  process. Also logged at WARNING level so background invocations
  (auto-init, launchd watcher) leave a trace regardless of terminal
  capture. Does NOT fire for caller-scoped incremental runs (e.g. the
  `refresh_index` MCP tool targeting a specific file) — zero matches there
  is the caller's choice, not a misconfiguration.
- `codevira register` success banner now nudges toward `codevira configure`.

### Internal

- 87 new tests:
  - 34 for v1.8 memory sharpening (focus inference priority rules, ranking
    tier ordering, dedup threshold behaviour, session-row-always-created
    invariant, NULL file_path fallback, session_id filtering + new ranking SQL)
  - 43 for `codevira configure` (scan_project with centralized-mode
    decoupling + skip_dirs honoring, multi-select prompt incl. non-TTY
    fallback + Ctrl+C clean-abort, config writer preserve/dedupe/idempotency,
    orchestrator edge cases incl. bootstrap on missing config, dry-run disk
    safety, corrupt-YAML handling, empty-extensions safety, PermissionError
    friendly wrapper, `--dirs`/`--extensions` normalization)
  - 10 for the zero-chunks hint (unit tests of the helper proving it writes
    to stderr not stdout + integration tests proving it fires ONLY for full
    or project-wide-incremental scans, not caller-scoped or normal "no files
    changed")
- Full test suite: **1,398 passing, 0 deterministic failures** (up from
  1,306 at v1.7.1 → +92). The two "pre-existing watchdog failures" that
  haunted earlier drafts of this CHANGELOG turned out to be an environment
  issue in a single dev machine (system Python 3.9 without `watchdog`);
  the pipx-installed v1.8.0 environment has all required deps. The one
  pre-existing flaky test (`test_concurrent_access_from_threads`) is now
  fixed by the `GlobalDB` WAL-enable retry loop described above.

### Verified environments

- **macOS (APFS)** + Python 3.9 system + Python 3.11 pipx: full regression
  passes; all interactive + non-interactive flows manually verified on three
  real projects (AgentStore, UDAP, ToolsConnector).
- **Cross-process + thread concurrency**: stress-tested (12 threads × 20
  writes, 8 subprocesses × 25 writes, 100 concurrent-read/write cycles) —
  0 errors, 0 data loss.

### Unverified environments / known gaps (candidates for v1.8.1 or v1.9)

- **Windows**: `os.replace` atomicity weakens when the destination is open
  by another process. If a Windows user has Claude Code reading
  `config.yaml` at the moment `codevira configure` writes it, the write
  may fail with `PermissionError`. Pre-existing risk; v1.8 does not fix
  and does not regress. Windows smoke-testing is a v1.9 scope item.
- **Network filesystems (NFS, SMB)**: atomic-replace guarantees are weaker
  on network FS. Unlikely in solo-dev environments (codevira's target);
  possible in enterprise setups.
- **Python 3.10, 3.12**: The APIs `codevira configure` uses are stable
  across 3.10+. Syntax-verified against 3.10+. **Python 3.13.7
  empirically verified** during v1.8 install validation (full pipx
  install + MCP handshake working). 3.10 and 3.12 are syntax-verified
  only. CI on all Python versions is a v1.8.x task.
- **Case-insensitive filesystem slugs**: On macOS APFS (default), paths
  differing only in case (`~/Documents` vs `~/documents`) produce
  different slugs for the same physical directory, creating split state.
  Pre-existing since v1.5 — fixing requires a migration step for existing
  users and is scoped to v1.9.
- **Interactive TTY automated coverage**: The interactive prompt flow is
  tested via mocked stdin + `sys.stdin.isatty`. A real terminal session
  was manually verified during development; automated TTY testing (via
  pexpect or similar) is a v1.8.x nice-to-have.
- **MCP client post-upgrade reload**: `codevira register` writes config;
  each MCP client (Claude Code, Cursor, Windsurf, Antigravity, Claude
  Desktop) needs to reload to see changes. Verified for Claude Code.
  Other clients may have edge cases that surface post-release.

### Known test flake (NOT v1.8; pre-existing)

- `test_chunk_error_continues_to_next_file` fails ~3/10 times in the full
  suite on Python 3.9 (system) due to a chromadb+pydantic version
  incompatibility raising `TypeError` during `import chromadb`, which
  `_check_search_deps()` doesn't catch (it only catches `ImportError`).
  **Not introduced by v1.8 and not touched by v1.8 code paths** — verified
  by measuring the same 3/10 flake rate on clean v1.7.1. v1.8 deliberately
  does not widen the exception catch because it would silently mask real
  dep issues; a proper fix belongs in a targeted follow-up PR with its own
  test coverage. Does not affect production users — the condition requires
  a specific dev environment (Py 3.9 + mismatched chromadb/pydantic).
- Regression guards added by the binocular review pass:
  - `test_centralized_mode_data_dir_and_project_root_decoupled` — catches
    the production bug where `data_dir.parent` was used where
    `get_project_root()` was required (centralized mode v1.6+).
  - `test_bootstraps_config_when_missing` — catches the workflow where
    `codevira register` was run but config.yaml hasn't been written yet
    (auto_init hadn't fired because no MCP tool call had happened).
  - `test_bootstrap_respects_dry_run` — catches bootstrap writing disk
    during `--dry-run`.
  - `test_fires_on_stderr_when_not_quiet` — catches zero-chunks hint
    leaking to stdout, which would corrupt the MCP JSON-RPC wire in stdio
    mode.
  - `test_empty_extensions_non_interactive_errors_exit_2` — catches
    `--extensions ""` being silently accepted, which would write an empty
    `file_extensions: []` and re-create the zero-chunks bug.
  - `test_ctrl_c_in_prompt_returns_exit_0` — catches KeyboardInterrupt
    propagating a traceback to the user.
  - `test_permission_error_on_write_exits_1` — catches PermissionError /
    OSError propagating a traceback when config.yaml isn't writable.
  - `test_honors_user_skip_dirs_from_config` — catches scan_project
    ignoring the user's explicit skip_dirs in config.yaml.

### Known limitations

- A running file-watcher or live MCP server session won't pick up config
  changes until it restarts (the watcher snapshots `watched_dirs` at boot).
  Restart your AI tool after `codevira configure` to apply changes.
- `yaml.safe_dump` doesn't preserve comments in `config.yaml`. First-time
  configs are auto-generated and have no comments; users who hand-edited
  may see formatting normalized after `codevira configure` rewrites the file.

### Unchanged (intentionally)

- No new MCP tools. No new tables. No schema migration.
- `search_decisions()` method signature unchanged.
- `log_session()` method signature unchanged.
- `get_session_context()` keys are additive — no removals.
- `auto_init.py`, `detect.py`, `gitignore.py`, and `metadata.json` writer
  untouched; `codevira configure` reuses all existing detection machinery.

---

## [1.7.1] — 2026-04-22 — Search Timeout Fix & Version Display

Two small but user-visible fixes on top of v1.7.0.

### Fixed

- **`search_codebase` timeout on first call** (reported by a user testing
  on Antigravity). The embedding model (`all-MiniLM-L6-v2`) was being
  instantiated fresh on every MCP tool call, which triggered a ~90MB
  download + PyTorch init on first ever use (30-60s on slow networks)
  and 1-3s of re-init overhead on every subsequent call. Antigravity's
  ~30s MCP tool timeout killed the query before the model finished loading.

  Three-layer fix:
  1. Module-level cache for the chroma client + embedding function,
     keyed by `db_dir`. Subsequent calls are now instant.
  2. Background `prewarm_embedding_model()` spawned at server startup
     (both stdio and HTTP transports). Model loads in parallel with
     the MCP handshake window.
  3. Cold-path timeout guard: if a query arrives while warmup is still
     in progress, returns `{"status": "warming", ...}` within 10 seconds
     instead of blocking until the MCP timeout fires. The agent gets a
     clean retryable response.

- **`codevira register` banner showed hardcoded `v1.6`** after upgrading
  to v1.7.0. Now reads `mcp_server.__version__` dynamically. Same fix
  applied to `metadata.json` version field written during auto-init and
  migration.

---

## [1.7.0] — 2026-04-18 — Token Efficiency & AI-First Tool Design

**The biggest release since v1.0.** We realized Codevira was dumping 15k-60k
tokens per session into AI agent context windows — defeating the entire
"92% token reduction" value prop. This release redesigns tool responses
around what agents actually need, not what the database can return.

### Changed — Dependency model
- **`chromadb` + `sentence-transformers` now required** (was `[search]` extra).
  `pip install codevira` installs all 36 MCP tools out of the box.
  Trade-off: ~500MB install (ML runtime) vs. ~50MB. Eliminates the
  "why doesn't semantic search work?" confusion.
- **`[search]` extra kept as no-op alias** for backwards compatibility.

### Changed — Token-efficient tool responses (the big one)

Every high-traffic tool now returns a **summary by default**, with opt-in
full data. On a 500-node project, a single agent session went from ~60k
tokens to ~5k.

- **`get_session_context`**: Compacted ~4k → ~800 tokens. Dropped
  `global_intelligence`/`indexing_progress` (admin data, not session data).
  Truncated decision/summary text. Nested `current_phase` at top level.
- **`get_node(path)`**: Default returns counts (`rules_count`,
  `dependencies_count`) + flags. Pass `full=True` for the full arrays.
  Typical response: ~100 tokens (was 500-3000).
- **`get_impact(path)`**: Default returns 10 affected files + protected/
  high-stability counts. Pass `summary_only=True` for just counts
  (~80 tokens — perfect for gate checks before modifying).
- **`search_codebase(query)`**: Default returns file/symbol pointers only.
  Pass `include_content=True` to inline chunk source (500-3000 tokens per
  match). `limit` capped at 20.
- **`search_decisions(query)`**: Default limit 5 (was 10), context truncated
  to 150 chars. Pass `full=True` for untruncated text. `limit` capped at 20.
- **`get_history(file)`**: Default limit 5 (was 20), text truncated.
  Pass `full=True` for untruncated. `limit` capped at 50.
- **`get_full_roadmap`**: Completed phases summarized (number + name + date
  + decision_count) instead of inlining all `key_decisions`. Pass
  `include_decisions=true` for the old behavior.
- **`list_nodes`**: Paginated (50 per page, max 500) with `offset` support.
  Response includes total count + per-layer distribution.

### Changed — AI-facing MCP tool surface trimmed to 23 tools (was 36)

12 tools moved to admin-only — they still work via `call_tool` dispatch
but are **hidden from `list_tools()`**. AI agents only see tools they
should use. The hidden tools are either:
- Dashboard/reporting (human workflows): `get_full_roadmap`,
  `get_project_maturity`, `find_hotspots`, `analyze_changes`, `get_graph_diff`
- Bulk discovery (replaced by targeted queries): `list_nodes`, `add_node`
- Background automation (self-managed): `refresh_graph`, `refresh_index`
- Redundant with session_context: `get_preferences`, `get_learned_rules`
- Dumps too many tokens: `export_graph` (can be 50k tokens)

Admins can still call these via CLI. Prompts like `architecture_overview`
still reference them server-side.

### Added
- **Non-blocking `refresh_index`**: Returns in <100ms with
  `{"status": "Refresh started in background"}`. Heavy work (graph regen +
  semantic embedding) runs in a daemon thread. Previously, this hung AI
  agents for minutes on 500+ file projects.
- **`codevira clean` command**: One-shot removal of all Codevira data, IDE
  configs, and services. `--all`, `--dry-run`, `-y` supported.
- **Google Antigravity global mode**: `codevira register` now includes
  Antigravity with a single global entry (was missing + wrong config path).
- **Browser-friendly landing page**: `GET /` on HTTP server returns helpful
  HTML with setup instructions for browsers. API clients still get JSON.

### Fixed
- **`refresh_graph` ignored its `file_paths` parameter** — dead code that
  always regenerated the entire graph. Cleaned up.
- **`generate_graph_sqlite` crashed on macOS system paths**: Now skips
  `Library`, `System`, `Applications`, `node_modules`, `.venv`, etc.,
  and catches `OSError`/`ValueError` per-entry so one bad symlink doesn't
  abort indexing.
- **Crash log test isolation**: `crash_logger._get_log_dir()` now uses
  `get_global_home()`. Tests no longer pollute the real user's crash log.
- **`_get_embedding_fn` ValueError not caught**: When chromadb is installed
  but sentence-transformers isn't, chromadb raises `ValueError`. Now caught.
- **Playbook `add_route` → `add_tool`**: The valid task type was renamed
  in code but the description still said `add_route`. Fixed.
- **Antigravity config path**: Was wrong (`~/.gemini/settings/`). Now uses
  the correct `~/.gemini/antigravity/mcp_config.json`.

### Added — Post-release enhancements (merged into 1.7.0)

- **`codevira status` is now fast** (~200ms for uninitialized projects,
  ~1s for initialized). Was ~5-6s because it was loading the ~90MB
  sentence-transformers embedding model just to count chunks. Now uses
  `collection.count()` which doesn't need the embedding function, and
  short-circuits entirely when there's no graph DB yet.
- **`codevira status --global`** flag shows launchd service state +
  cross-project memory stats in a dedicated panel. Works on both
  initialized and uninitialized projects.
- **`codevira status --check-stale`** flag opt-in for the slow SHA256
  file-walk (was always-on, made status take 5s+).
- **`codevira clean --legacy`** — remove `.codevira.migrated/` backup
  directories accumulating across all initialized projects. Shows size
  and confirms before deletion.
- **`logs.retention_days` actually works now** (was dead config in earlier
  versions). Opt-in only — default 0 keeps sessions/decisions forever.
  Set > 0 for privacy-driven time-bounded history. Runs at most once
  per 24h at server startup.
- **HTTP/HTTPS transport marked as PREVIEW** (single-project only). The
  server binds to one project at startup and cannot switch contexts per
  request. Multi-project HTTPS routing via MCP `initialize` `rootUri` is
  the top v1.8 priority. `codevira serve` prints a preview warning on
  startup. README / FAQ / PROTOCOL updated to position stdio as the
  clear recommendation for multi-project work.
- **Dead-code audit** — removed 4 unused functions (`find_project_by_remote`
  in global_db, `get_file_outcome_summary`, `add_open_changeset`,
  `remove_open_changeset`), renamed `get_changeset` → `_get_changeset`
  (was module-private usage only). Wired up 3 unused-but-useful functions
  (`launchd_status`, `cleanup_legacy_dir`, `get_global_stats`) into the
  CLI where they belong.
- **Open-source readiness pass** — removed stray test-playground files
  from git, fixed PR template typo (`mcp-server` → `mcp_server`), replaced
  hardcoded author username in docstring examples (`/Users/sachin/...`
  → `/Users/alice/...`), added `__all__` + `__version__` to
  `mcp_server/__init__.py`, removed duplicate `requirements.txt`.

### Tests
- 1,306 tests passing (added 15 new tests for `log_retention.py`)

---

## [1.6.2] — 2026-04-16 — Crash Log Isolation & Browser UX

### Fixed
- **Crash log test isolation**: `crash_logger._get_log_dir()` now uses
  `get_global_home()` instead of hardcoding `~/.codevira/logs/`. Tests
  no longer pollute the real user's crash log with pytest mock tracebacks.
- **`_get_embedding_fn` ValueError not caught**: When chromadb is installed
  but sentence-transformers isn't, chromadb wraps the ImportError as a
  ValueError. `_get_embedding_fn` now catches both and re-raises as
  ImportError for consistent handling by callers.

### Added
- **Browser-friendly landing page**: `GET /` on the HTTP server now returns
  a helpful HTML page for browsers (with setup instructions) instead of
  just JSON. API clients with `Accept: application/json` still get JSON.

---

## [1.6.1] — 2026-04-16 — Stability, Graceful Degradation & Cleanup

### Added
- **`codevira clean` command**: One-shot removal of all Codevira data, IDE configs,
  and services. Supports `--all` (per-project artifacts), `--dry-run` (preview),
  and `-y` (skip confirmation).
- **Google Antigravity global mode**: `codevira register` now includes Antigravity
  with a single global entry — no per-project hardcoded paths.

### Fixed
- **Graceful degradation when chromadb not installed**: `refresh_index` and
  `cmd_incremental` now work in graph-only mode instead of crashing with
  ImportError. Background file watcher no longer generates noisy exceptions
  on every file save.
- **`sys.exit()` crashes eliminated**: `server.py` module-level import failure
  now uses stderr + raise instead of corrupting the MCP stdio protocol.
  `cmd_incremental` no longer kills the MCP server process from background
  watcher threads.
- **Binary resolution in user-facing output**: `codevira init` "For other AI
  tools" section now shows the resolved `codevira` binary path instead of a
  hardcoded Python interpreter path (e.g. `/opt/homebrew/...`).
- **Antigravity config path**: Fixed from `~/.gemini/settings/mcp_config.json`
  (wrong) to `~/.gemini/antigravity/mcp_config.json` (correct).
- **Rich markup escaping**: `codevira[search]` install hints now display
  correctly — Rich no longer strips `[search]` as a style tag.
- **`codevira status` without chromadb**: Shows "Semantic Search: not installed"
  with install tip instead of crashing. Added graph node count to status.
- **Git hook uses full binary resolution**: Post-commit hook now uses
  `_resolve_command()` instead of simple `shutil.which`.

### Performance
- **`get_data_dir()` caching**: Result cached per project root. First call runs
  subprocess + metadata scan; subsequent calls are O(1) dict lookups.
- **`set_project_dir()` cache invalidation**: Changing the project root now
  clears the data-dir cache automatically.
- **Unbounded join timeout**: Background semantic indexing thread capped at
  5 minutes; server continues in graph-only mode if it hangs.

### Changed
- **Package renamed**: `codevira-mcp` → `codevira`. Install with `pip install
  codevira`. CLI command is now `codevira` (not `codevira-mcp`).
- **Removed unused `gitpython` dependency**: CodeVira uses `subprocess` for
  all git operations. Saves ~20MB install weight.
- **Removed out-of-scope rule files**: REST API standards, SSE/UI events,
  TUI layout/keybinding rules — none apply to an MCP server.
- **Removed vendor-specific secret patterns from crash logger**: Stripe, AWS,
  GitHub token regexes were irrelevant to CodeVira's scope.
- **Test isolation hardened**: Autouse fixture clears `_data_dir_cache` and
  resets `_project_dir_override` between every test.
- **`_init_done` renamed to `_init_started`**: Name matches semantics — the
  flag signals thread launch, not completion.
- **`install_launchd()` accepts `project_dir`**: Adds `--project-dir` to
  ProgramArguments and `WorkingDirectory` to the plist.

---

## [1.6.0] — 2026-04-03 — True Zero-Friction: No Init, No Config, Just Works

### Added — Centralized Storage
- **`~/.codevira/projects/<key>/`**: All project data now lives centrally, keyed by sanitized path. No more `.codevira/` directories polluting project repos.
- **`mcp_server/paths.py` v1.6 resolution chain**: `get_data_dir()` checks centralized dir → git remote lookup (survives renames) → legacy `<root>/.codevira/` fallback → defaults to centralized for new projects.
- **`_discover_project_root()`** now uses project markers (`.git`, `pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml`) instead of requiring `.codevira/config.yaml`.
- **`mcp_server/migrate.py`** (NEW): `detect_migration_needed()` + `migrate_to_centralized()` — safe WAL-mode SQLite backup, copies graph.db/codeindex/config.yaml/roadmap.yaml, writes metadata.json, renames old `.codevira/` to `.codevira.migrated/` as safety net. Idempotent.
- **Auto-migration on server startup**: Both stdio (`server.py`) and HTTP (`http_server.py`) servers detect and migrate legacy projects automatically.
- **`indexer/global_db.py`**: Added `git_remote TEXT` column to `projects` table. `register_project()` now accepts `git_remote` parameter. New `find_project_by_remote()` method for rename-resilient lookup.

### Added — .gitignore-Aware File Discovery
- **`mcp_server/gitignore.py`** (NEW): `load_gitignore_spec()` recursively loads all `.gitignore` files (including nested). `discover_source_files()` walks the full project tree with gitignore + safety-net exclusions. `infer_language_from_files()` counts extensions to detect dominant language.
- **`pathspec>=0.12.0`** added as base dependency.
- **`mcp_server/detect.py`**: `_scan_dominant_language()` and `detect_watched_dirs()` now delegate to `discover_source_files()` + `infer_language_from_files()` with legacy fallback.

### Added — Auto-Init on First Tool Call
- **`mcp_server/auto_init.py`** (NEW): `ensure_project_initialized()` — fast-path no-op if already done, otherwise starts background thread that auto-detects project, creates centralized dirs, writes config.yaml + metadata.json, registers in global.db, builds graph and index.
- **`server.py call_tool()`**: Calls `ensure_project_initialized()` before every tool dispatch (< 1ms no-op overhead after first call).
- **Graceful degradation**: `search_codebase()` returns `{status: "indexing", message: "..."}` instead of error while index is building. `get_node()` returns `{status: "initializing", ...}` for missing nodes during graph build.
- **`get_session_context()`** now includes `indexing_progress` field when background init is running.

### Added — Global IDE Registration (v1.6)
- **`codevira register`** (NEW CLI subcommand): One-time global injection into all detected IDEs. Works for every project automatically. No per-project `init` required.
- **`codevira register --claude-desktop`**: Configure Claude Desktop specifically (stdio mode, full binary path, --project-dir).
- **`codevira register --http-url https://localhost:7443/mcp`**: Inject HTTP URL format into Claude Code global settings.
- **`mcp_server/ide_inject.py` v1.6**: Added Claude Desktop injection (`_inject_claude_desktop()`), global mode functions (`inject_global_claude_code/cursor/windsurf()`), HTTP URL injection (`inject_claude_http_url()`). Fixed Windows cross-platform bug (`sysconfig.get_path("posix_user")` → `"nt_user"` on Windows). Fixed Antigravity server name sanitization (regex handles all special chars).

### Added — macOS Service Auto-Start
- **`mcp_server/launchd.py`** (NEW): `install_launchd(port, use_https)` generates `~/Library/LaunchAgents/com.codevira.mcp-serve.plist` and loads it. `uninstall_launchd()` removes it. `launchd_status()` reports current state.
- **`codevira serve --install-service`**: Install macOS launchd plist so HTTP server starts on login.
- **`codevira serve --uninstall-service`**: Remove the launchd service.

### Fixed — Module-Level Path Evaluation
- **`indexer/index_codebase.py`**: Removed module-level `PROJECT_ROOT = get_project_root()` and `INDEX_DIR = get_data_dir() / "codeindex"`. Replaced with lazy `_project_root()` and `_index_dir()` functions. All 12 call sites updated.
- **`indexer/outcome_tracker.py`**: Removed module-level `PROJECT_ROOT = get_project_root()`. Replaced with lazy `_project_root()`. All 2 call sites updated.
- **`indexer/chunker.py`**: Removed module-level `_config = _load_config()` and derived variables. Replaced with `@functools.lru_cache` `_get_project_config()` function. All call sites updated.

### Fixed — Thread Safety
- **`indexer/index_codebase.py`**: Added `_chroma_write_lock` (threading.Lock) around all ChromaDB write operations. Background watcher's `_do_reindex()` and `start_background_full_index()` both acquire this lock — prevents concurrent write corruption.
- **`start_background_full_index()`** (NEW): Start a full index rebuild in a background daemon thread, used by auto_init.py.

### Fixed — HTTP Server Cert Path
- **`mcp_server/http_server.py`**: Module-level `_CERTS_DIR = Path.home() / ".codevira" / "certs"` replaced with lazy `_certs_dir()` function using `get_global_home()`. Cert file accessors updated to functions `_cert_file()` / `_key_file()`.

---

## [1.5.2] — 2026-04-03 — HTTP Transport + Claude Desktop Support

### Added
- **HTTP/Streamable transport** (`mcp_server/http_server.py`): New `codevira serve [--port N] [--https] [--host ADDR]` command starts a persistent MCP HTTP server using the MCP Streamable HTTP 2025-03-26 spec. Endpoint: `/mcp`. Health check: `GET /`.
- **HTTPS with mkcert**: `--https` flag auto-generates trusted localhost certificates to `~/.codevira/certs/` using mkcert. Certs are reused on subsequent runs.
- **Claude Desktop support**: `claude_desktop_config.json` now documented and auto-injected correctly using `command`+`args` (stdio) format, which is the only format Claude Desktop supports.
- **Transport decision table**: README, PROTOCOL, and FAQ updated with a clear matrix — which transport to use for each client (Claude Desktop, Claude Code CLI, Cursor, Windsurf, Antigravity).
- **`NODE_EXTRA_CA_CERTS` setup guide**: FAQ documents the one-time mkcert trust setup required for Claude Code CLI to accept local HTTPS certs.

### Fixed
- `--project-dir` flag now works both before and after the `serve` subcommand (argparse previously rejected it after the subcommand name).

---

## [1.5.0] — 2026-04-02 — Zero-Config Global Memory + Deep Graph Intelligence

### Added — Zero-Config Init
- **Auto project detection** (`mcp_server/detect.py`): `codevira init` now requires zero prompts. Language, watched dirs, and file extensions are inferred from project markers (`Cargo.toml`, `go.mod`, `tsconfig.json`, `pyproject.toml`, `package.json`, etc.) across 15 languages.
- **IDE auto-inject** (`mcp_server/ide_inject.py`): On `init`, automatically writes MCP server config into Claude Code (`.claude/settings.json`), Cursor (`.cursor/mcp.json`), Windsurf (`.windsurf/mcp.json`), and Google Antigravity config — non-destructively, merging with existing entries.
- **CLI flags**: `--name`, `--language`, `--dirs`, `--ext`, `--no-inject` for overriding auto-detection without interactive prompts.

### Added — Cross-Project Global Memory
- **Global DB** (`indexer/global_db.py`): `~/.codevira/global.db` aggregates preferences and learned rules across all projects. Tables: `projects`, `global_preferences`, `global_rules`.
- **Global sync** (`mcp_server/global_sync.py`): On server startup, imports global preferences (frequency ≥ 3) and rules (confidence ≥ 0.6) into the current project with 0.8× decay. On session end, exports project-level signals back to global.
- **`get_global_stats()` in `get_session_context()`**: Single-call context now includes cross-project intelligence count.
- **Paths** (`mcp_server/paths.py`): `get_global_home()` / `get_global_db_path()` create `~/.codevira/` on first use.

### Added — Function-Level Call Graph
- **`symbols` table** in SQLite: stores functions/classes/methods with name, kind, signature, parameters, return type, start/end line, docstring, visibility.
- **`call_edges` table** in SQLite: caller → callee relationships with line numbers, resolved at index time.
- **`add_symbol()`, `add_call_edge()`, `get_callers()`, `get_callees()`, `get_symbols_for_file()`, `find_symbol()`, `find_hotspot_functions()`, `find_high_fan_in()`** — 8 new SQLite methods.
- **Phase 2/3 indexing** in `graph_generator.py`: After file nodes, populates symbols via `_get_python_symbols_detailed()` (ast.walk with call extraction), then resolves cross-file call edges.

### Added — Deep Graph Tools (3 new MCP tools)
- **`query_graph(file_path, symbol?, query_type)`**: Traverses call graph for `callers`, `callees`, `tests`, `dependents`, or `symbols` — function-level, not just file-level.
- **`analyze_changes(base_ref?, head_ref?)`**: Function-level risk scoring for every changed file — flags missing tests, counts callers, identifies high-risk changes.
- **`find_hotspots(threshold?)`**: Finds large functions (>50 lines), high fan-in (>5 callers), high fan-out nodes — complexity heatmap for the codebase.

### Added — MCP Workflow Prompts (5 prompts)
- **`review_changes`**: Staged diff + blast radius + risk score in one prompt.
- **`debug_issue`**: Symptom → affected files → call chain → hypothesis.
- **`onboard_session`**: Full project context catch-up for new AI sessions.
- **`pre_commit_check`**: Test coverage gaps + high-risk functions before commit.
- **`architecture_overview`**: Module map + hotspots + dependency summary.

### Added — Tests
- **`tests/test_v15_zero_config.py`**: 31 new tests covering auto-detection, IDE inject, global DB, call graph, hotspot detection, MCP prompts, and global sync lifecycle.

### Changed
- **`mcp_server/cli.py`**: Replaced all 4 `input()` calls with `auto_detect_project()`; replaced manual JSON printing with `inject_ide_config()`; registers project in global DB on init.
- **`mcp_server/server.py`**: Registered 3 new graph tools + 5 MCP prompts via `@server.list_prompts()` / `@server.get_prompt()`; runs `import_global_to_project()` on startup.
- **`mcp_server/tools/learning.py`**: `get_session_context()` now includes `global_intelligence` stats.

### Verified
- Full tool audit: **36/36** tool dispatches registered (33 tools + 3 new graph tools).
- MCP prompts: **5/5** registered and resolvable.
- Unit tests: **101/101** pass (70 existing + 31 new).

---

## [1.4.0] — 2026-04-02 — Living Memory: Adaptive Learning & Real Dependency Graph

### Added — Dependency Graph (was broken, now works)
- **Dependency edges wired up**: `extract_imports()` is now called during graph generation, populating the `edges` table via new `add_edge()` / `remove_edges_for_node()` methods. `get_impact()` now returns real blast-radius results (was always empty before).
- **Tree-sitter import resolution**: Enhanced `_extract_imports_treesitter()` to resolve TypeScript/JS relative imports, Go package imports, and Rust use paths to actual project file paths.
- **Edge auto-refresh**: Dependency edges are re-derived on every incremental index and live file-watcher trigger — edges stay current within 2 seconds of file save.

### Added — Adaptive Learning Engine (7 new MCP tools)
- **`get_decision_confidence(file_path?, pattern?)`**: Returns outcome-based confidence scores — how often past decisions in an area were kept, modified, or reverted.
- **`get_preferences(category?)`**: Returns learned developer style preferences (naming, structure, patterns) from post-edit correction signals.
- **`get_learned_rules(file_path?, category?)`**: Returns auto-generated rules from observed patterns — test pairing, import hotspots, co-change files, recurring decision phrases.
- **`get_project_maturity()`**: Returns a 0–100 maturity score combining session count, file coverage, confidence, learned rules, and preference signals.
- **`get_session_context()`**: Single "catch me up" call for cross-tool continuity. Returns current roadmap phase, open changesets, recent decisions with confidence, top preferences, and active rules.
- **`export_graph(format, scope?)`**: Generates dependency diagrams in Mermaid or DOT format, with stability-based node styling.
- **`get_graph_diff(base_ref?, head_ref?)`**: Shows which graph nodes changed between git refs, their stability, do_not_revert flags, and union blast radius.

### Added — Backend (3 new files)
- **`indexer/outcome_tracker.py`**: Git-based feedback loop — analyzes post-session git history to classify changes as kept, modified, or reverted. Feeds confidence scoring and preference learning.
- **`indexer/rule_learner.py`**: Pattern detection engine — infers test pairing rules, import hotspot rules, decision pattern rules, and co-change rules from session history.
- **`mcp_server/tools/learning.py`**: MCP tool implementations for all 7 learning tools, including maturity scoring and cross-tool session handoff.

### Added — SQLite Schema (3 new tables)
- **`outcomes`**: Tracks kept/modified/reverted outcomes per decision with delta summaries.
- **`preferences`**: Stores developer style signals with frequency counts and examples.
- **`learned_rules`**: Auto-generated rules with confidence scores, categories, and file pattern matching.

### Changed
- **`generate_graph_sqlite()`** now returns `edges_added` count alongside `nodes_added` / `nodes_skipped`.
- **MCP server startup** now runs outcome analysis and rule inference on boot (best-effort, non-blocking).

### Verified
- Full tool audit: **33/33** tool dispatches registered and passing.
- Unit tests: **70/70** pass (41 existing + 22 new + 7 edge-case).
- Real codebase validation: 57 dependency edges populated, blast radius returns 27 affected files for core modules.

---

## [1.3.1] — 2026-03-26 — MCP Tool Dispatch Hotfix

### Fixed
- **`write_session_log` crash**: Simplified from 12 mismatched parameters to 6 clean parameters (`session_id`, `task`, `phase`, `files_changed`, `decisions`, `next_steps`). The MCP schema now expects `decisions` as structured `list[object]` with `{file_path, decision, context}` instead of plain strings. Both `documenter.md` copies updated to match.
- **`search_codebase` crash**: Server dispatch passed `limit=` and `layer=` but function expects `top_k=` and has no `layer` param. Fixed dispatch to use `top_k=`.
- **`add_node` crash**: Server dispatch passed `graph_file=` but function doesn't accept it. Removed from dispatch and schema.
- **`get_history` crash**: Server dispatch passed `n=5` but function only accepts `file_path`. Removed `n` from dispatch and schema.
- **`refresh_index` crash**: Server dispatch passed `None` via `.get()` but function expects `list[str]`. Added `or []` fallback.
- **`update_node` crash**: Dispatch was calling `update_node_after_change()` from `changesets.py` which had a **broken import** (`from tools.graph import _load_all_nodes` — function doesn't exist). Switched to SQLite-based `update_node()` from `graph.py`.
- **Schema accuracy**: Removed `n` parameter from `get_history` schema and `graph_file` parameter from `add_node` schema — these params were advertised to AI agents but never accepted by the backend.
- **Documentation sync**: Updated both `agents/documenter.md` and `mcp_server/data/agents/documenter.md` to show correct 6-param `write_session_log` usage with structured decisions.

### Verified
- Full dispatch audit: **26/26** tool dispatches pass parameter matching tests.
- Unit tests: **37/37** pass.

---

## [1.3.0] — 2026-03-26 — Persistence Overhaul, Live Auto-Watch & Parser Hardening

### Added
- **Multi-language support expansion**: Added `tree-sitter-language-pack` to seamlessly support AST parsing, `get_signature`, and `get_code` across 14+ languages including Java, C#, Ruby, PHP, and C++.
- **SQLite Graph Database**: Migrated context graph from `.yaml` files to a single, high-performance `graph.db` SQLite database.
- **SQLite Memory & Session Logs**: Agent session logs and decisions are now stored directly in the `graph.db` `sessions` and `decisions` tables, deprecating `.md` and `.yaml` log files.
- **Blast-Radius Analysis**: Upgraded `get_impact` to use recursive CTE SQL queries for lightning-fast dependency tracing.
- **Hash-based Incremental Indexing**: Replaced modification timestamp checks with `SHA-256` content hashing, allowing the indexer to completely skip unmodified or purely "touched" files.
- **Live Auto-Watch (Default)**: The MCP server now automatically starts a background file watcher on boot. Source file changes are detected via `watchdog` and the index is incrementally updated after a 2-second debounce window — no manual `codevira index` or git commit needed. CLI `--watch` mode and post-commit hook remain available as alternatives.

### Fixed & Hardened (Chaos Testing)
- **Config Nesting Bug (Critical)**: `_load_config()` now correctly extracts the `project` sub-dict from `config.yaml`, resolving a failure where the indexer fell back to scanning `src/` (non-existent) instead of the configured `watched_dirs`, resulting in 0 chunks indexed.
- **Chunk Deduplication**: Full rebuild and incremental indexing no longer produce duplicate entries when `watched_dirs` contains overlapping paths (e.g., `"."` alongside `"indexer"`, `"mcp_server"`).
- **Rust `is_public` Detection**: Fixed a broken comparison (`"pub " in _node_text(node, b"pub ")`) that always returned `False`. Now correctly checks for `visibility_modifier` AST nodes and source text prefix.
- **Go Struct/Interface Detection**: `type_declaration` nodes now properly traverse `type_spec` children to extract `struct_type` and `interface_type` kinds, which were previously missed entirely.
- **Rust Import Extraction**: `use_declaration` nodes (e.g., `use std::collections::HashMap`) now extract scoped module paths, not just quoted strings (which only worked for JS/TS).
- **Stale Test Fixture**: Updated `test_unsupported_language` to use `"brainfuck"` instead of `"java"` since Java is now a supported language via `tree-sitter-language-pack`.

---

## [1.2.0] — 2026-03-24 — Language Expansion & Developer Experience

### Added
- **Multi-language support via tree-sitter**: Full AST-based feature parity for **TypeScript**, **Go**, and **Rust** alongside Python.
- **`indexer/treesitter_parser.py`**: Unified tree-sitter parser foundation with language-specific queries for symbol extraction, import parsing, docstring extraction, and visibility detection.
- **Multi-language chunking** (`indexer/chunker.py`): `chunk_file()` and `extract_imports()` dispatch to tree-sitter for `.ts`, `.tsx`, `.go`, `.rs` files; Python files continue using stdlib `ast`.
- **Multi-language code reader** (`mcp_server/tools/code_reader.py`): `get_signature()` and `get_code()` now support all 4 languages — `.py`-only gate removed.
- **Multi-language graph generation** (`indexer/graph_generator.py`): `generate_graph_node()`, `_get_module_docstring()`, `_get_public_symbols()` dispatch to tree-sitter for non-Python files.
- **Multi-language playbook rules** (`mcp_server/data/rules/multi-language.md`): Language-specific coding standards for TypeScript, Go, and Rust.
- **`codevira` CLI entry point**: Consolidated `codevira` commands into a shorter `codevira` global alias for simpler daily use (`codevira init`, `codevira index`, `codevira status`).
- **Index health dashboard**: the `status` command now displays a highly readable `rich` Table and Panel outlining index statistics, outdated files, and timestamp.
- **Progress bar for indexing**: Full and incremental `index` commands now display a visual `rich.progress` bar for chunk indexing progress.
- **Global Installation Support**: Built-in support to run `codevira` from anywhere without virtual environment dependencies, correctly resolving the target `cwd` path instead of strictly `__file__`.
- **36 tree-sitter parser tests** (`tests/test_treesitter_parser.py`): Comprehensive coverage for all 3 languages.
- **Test fixtures**: Sample files for TypeScript, Go, and Rust in `tests/fixtures/`.

### Changed
- `iter_source_files()` now reads `file_extensions` from config instead of hardcoding `.py`.
- `config.example.yaml` updated to document full support for all 4 languages.

### Fixed & Hardened (Destructive Testing)
- **CLI Startup Crash**: Removed an erroneous nested `asyncio.run()` wrapper in `mcp_server/cli.py` that caused fatal `ValueError: a coroutine was expected` crashes when the CLI was executed as a raw MCP server.
- **AST Relative Import Bug**: Fixed a `NoneType` attribute error in Python AST chunking where relative imports (`from . import x`, level > 0) caused the indexer to fail.
- **Database Corruption Recovery**: Deep OS-level chaos testing revealed that corrupted ChromaDB files or locked `.codevira` directories leaked raw SQLite stack traces. Added robust interception that outputs formatted, step-by-step shell commands instructing developers how to rebuild the missing database (`rm -rf ... && codevira index --full`), bypassing the panic.
- **Idempotent Missing State**: Running `codevira index` without an initialized configuration safely warns `No baseline found...` instead of faulting.

### Dependencies
- Added `tree-sitter>=0.23`, `tree-sitter-typescript>=0.23`, `tree-sitter-go>=0.23`, `tree-sitter-rust>=0.23`.
- Added `rich>=13.0.0` for premium terminal output and formatting.

## [1.1.2] — 2026-03-09

### Added
- **Global MCP Client Guide:** Added explicit documentation in `README.md` and `FAQ.md` explaining how to configure uniquely named servers (e.g., `codevira-project-a`) to prevent cross-project roadmap contamination when using global clients like Google Antigravity or Claude Desktop.
- **Gitignore Safeguard:** Added `.codevira/` to the default project `.gitignore` to prevent auto-generated configuration and database files from being accidentally committed to public repositories.

---

## [1.0.0] — 2026-03-06 — Initial Release

### Added

**Core MCP Server — 26 tools across 5 modules**
- `get_node`, `get_impact`, `list_nodes`, `add_node`, `update_node`, `refresh_graph`, `refresh_index` — context graph tools
- `get_roadmap`, `get_full_roadmap`, `get_phase`, `update_next_action`, `update_phase_status`, `add_phase`, `complete_phase`, `defer_phase` — roadmap tools
- `list_open_changesets`, `get_changeset`, `start_changeset`, `complete_changeset`, `update_changeset_progress` — changeset tools
- `search_codebase`, `search_decisions`, `get_history`, `write_session_log` — search and session tools
- `get_signature`, `get_code` — Python AST code reader tools
- `get_playbook` — curated task rule lookup

**Indexer**
- ChromaDB + sentence-transformers semantic code index
- Python AST chunker with function/class-level granularity
- Auto-generated context graph stubs from imports and docstrings
- Incremental indexing (only changed files since last build)
- `--full`, `--status`, `--watch`, `--generate-graph`, `--bootstrap-roadmap` CLI flags
- Config-driven via `.agents/config.yaml` (watched_dirs, language, file_extensions, collection_name)

**Agent System**
- Seven agent persona definitions: Orchestrator, Planner, Developer, Reviewer, Tester, Builder, Documenter
- Session protocol (`PROTOCOL.md`) with mandatory start/end steps
- 16 engineering rules files covering coding standards, testing, API design, git governance, and more

**Developer Experience**
- `roadmap.yaml` auto-stub on first `get_roadmap()` call — zero setup required
- Git post-commit hook for auto-reindex on every commit
- `config.example.yaml` template for quick project setup
- Graph node schema reference (`graph/_schema.yaml`)

**Documentation**
- Full README with quickstart, tool reference, agent personas, language support table
- `PROTOCOL.md` — session protocol for AI agents
- `FAQ.md` — setup, usage, architecture, and troubleshooting
- `ROADMAP.md` — public project roadmap with versioned milestones
- `CONTRIBUTING.md` — contribution guide including AI-assisted workflow
- `CODE_OF_CONDUCT.md`, `SECURITY.md`
- GitHub issue templates (bug report, feature request) and PR template

**Language Support**
- Full support: Python (AST chunking, get_signature, get_code, auto graph stubs)
- Partial support: TypeScript, Go, Rust (regex chunking; all non-AST tools work)
