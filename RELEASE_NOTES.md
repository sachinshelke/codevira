# Release notes

Short, plain-words notes for the current release. For every earlier version
(1.0.0 to 4.2.0) see [CHANGELOG.md](CHANGELOG.md); upgrade steps are in
[MIGRATING.md](MIGRATING.md).

---

# 4.3.0

**Upgrade: this release stops codevira losing memory without telling you.**
After `pipx upgrade codevira`, restart your AI tools so their codevira server
reloads (a 4.2.0 server that is still running keeps the old behaviour).

## Memory is no longer lost quietly

- **`write_session_log` keeps what you give it.** Since 2.2.0 it dropped the
  decisions, files and next steps you passed while answering "logged". Now all
  three are kept, each decision is also searchable, and one that repeats an
  existing decision links to it. Logs written before 4.3.0 cannot be recovered;
  decisions saved with `record_decision` were never affected.
- **Renaming or moving a project folder no longer splits its memory in two.** A
  running server whose folder disappears now answers `project_folder_missing`
  and writes nothing; it works again as soon as the folder is back.
- **The roadmap moves with the project.** It now lives in
  `<project>/.codevira/roadmap.yaml` like the rest of your memory. An old copy
  under `~/.codevira/projects/` is adopted once and renamed, never deleted. A
  project renamed *before* you upgrade is not repaired automatically; run
  `scripts/codevira-memory restore <folder>` from a checkout of this repository.
- **A server that was upgraded under it stops** and answers `codevira_upgraded`
  instead of mixing old and new code. Restart your AI tool when you see it.
- `codevira export --format sql` refuses, and writes nothing, when it would
  produce a dump missing your decisions. Use the JSON export.

## One shared Codevira for all agents and projects (optional)

Instead of one codevira process per agent per project, run one:

```bash
codevira daemon install                  # macOS: start at login, restart on crash
codevira setup --daemon --all-projects   # point your AI tools at it
```

It listens on `127.0.0.1` only, needs a token (`~/.codevira/daemon/token`), and
every request names its project; a request that names none is refused. Undo with
`codevira setup --no-daemon` and `codevira daemon uninstall`. Nothing changes
unless you run these.

## Faster and quieter

- **Saving a file reindexes only what changed**, in one transaction, instead of
  rebuilding the whole graph (the changelog measured 4 to 10 seconds of CPU per
  save before).
- **The file watcher no longer piles up threads or keeps the CPU busy**
  ([#19](https://github.com/sachinshelke/codevira/issues/19)).
- **Git worktrees are no longer projects.** They belong to their main checkout:
  no separate entry in `codevira projects`, no indexing of worktree copies, and
  leftover caches are cleaned automatically (nothing that holds memory is
  deleted; a list is written to `~/.codevira/logs/prune-<time>.json`).

## Also fixed

- Releases can no longer be published over a failing or unchecked CI.
- Secrets nested in a session log or a tag are scrubbed; GitHub, Slack and
  Anthropic tokens are recognised as secrets.

Full list and details: [CHANGELOG.md](CHANGELOG.md#430--2026-11-27).
