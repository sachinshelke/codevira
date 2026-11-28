# Roadmap Lifecycle Guide

The `roadmap.yaml` file is the AI agent's living memory of your project's progress. It answers the question: *"Where are we, and what needs doing next?"*

> **Current (4.3.0):** the roadmap is always `<project>/.codevira/roadmap.yaml`
> and moves with the project (a linked git worktree uses its main checkout's
> file). Before 4.3.0 it was read from a centralized copy under
> `~/.codevira/projects/<key>/`; an existing centralized copy is adopted once
> and renamed `roadmap.yaml.moved-into-project` (see [MIGRATING.md](../MIGRATING.md)).
> `.codevira/` is per-machine by default (git-ignored); `codevira init --shared`
> commits it so a team shares the roadmap. The `changesets` feature was
> removed in 3.0.0, so `open_changesets` appears only in older files. Roadmap
> mutations are lock-guarded (`mcp_server.storage.atomic.file_lock`), so
> concurrent sessions do not corrupt the file.

---

## Table of Contents

1. [What is the roadmap?](#what-is-the-roadmap)
2. [How init auto-generates it](#how-init-auto-generates-it)
3. [Roadmap YAML schema](#roadmap-yaml-schema)
4. [How the roadmap evolves during development](#how-the-roadmap-evolves-during-development)
5. [Manual editing guide](#manual-editing-guide)
6. [Troubleshooting](#troubleshooting)

---

## What is the roadmap?

The roadmap is a YAML file at `<project-root>/.codevira/roadmap.yaml` that tracks:

- **What phase of development you're in** (e.g., "Phase 2 — Auth System")
- **What the agent should do next** (`next_action` field — updated at session end)
- **Past phases** (so the agent understands project history)

The AI agent reads the roadmap at the start of every session via `get_roadmap()`. It's the first thing it calls.

---

## How init auto-generates it

When you run `codevira init`, it creates a one-phase stub at
`<project-root>/.codevira/roadmap.yaml`, only if the file doesn't already exist
(never overwrites). `get_roadmap()` also creates a minimal stub on first call
if the file is missing.

### Auto-generated stub example

```yaml
project: my-project
version: '1.0'
current_phase:
  number: 1
  name: 'Phase 1: Initial Development'
  status: in_progress
  next_action: Review architecture and implement core components.
  description: Bootstrap project and core architecture.
  goal: Bootstrap project and core architecture.
upcoming_phases: []
deferred: []
completed_phases: []
```

(The exact wording of the stub can differ by entry point; the structure is what
matters.) The first `add_phase` call replaces a generated "Getting Started" or
"Initial Development" stub rather than queueing behind it.

**What to do after init:**
- Open `<project-root>/.codevira/roadmap.yaml` in your editor
- Replace the stub phase name with your actual current phase
- Update `goal` with what you're actually building
- Add `upcoming_phases` for future work

---

## Roadmap YAML schema

```yaml
project: <string>           # Project name (from directory name on init)
version: "1.0"              # Schema version

current_phase:
  number: <int>             # Phase number (1-based)
  name: <string>            # Short phase title (e.g. "Auth System")
  status: <string>          # in_progress | blocked | pending
  goal: <string>            # What this phase achieves
  next_action: <string>     # What the agent should do next (updated by agent at session end)
  blocker: <string>         # Present only while status is blocked
  description: <string>     # Longer description (optional)

upcoming_phases:            # Planned future phases (ordered)
  - number: <int>
    name: <string>
    goal: <string>
    status: pending

completed_phases:           # Finished phases (historical record)
  - number: <int>
    name: <string>
    goal: <string>
    status: done
    completed_date: <YYYY-MM-DD>

deferred:                  # Deprioritized phases (not abandoned, just postponed)
  - number: <int>           # (an older `deferred_phases:` key is still read)
    name: <string>
    goal: <string>
    status: deferred
    reason: <string>
```

---

## How the roadmap evolves during development

The agent updates the roadmap automatically through MCP tool calls. You don't need to manually update it during normal development.

### Tool → roadmap change mapping

| MCP tool call | What the agent calls it for | What changes in roadmap.yaml |
|---|---|---|
| `get_roadmap()` | Session start — orient to current state | Read-only |
| `get_phase(phase_number)` | Read one phase | Read-only |
| `update_phase_status("in_progress")` | Starting work on the current phase | `current_phase.status = in_progress` |
| `update_phase_status("blocked", blocker="...")` | Blocked on something external | `current_phase.status = blocked`, `blocker` set |
| `update_next_action("...")` | Session end — record what to do next | `current_phase.next_action = ...` |
| `add_phase(phase, name, description)` | Planning a new upcoming feature | New entry appended to `upcoming_phases` |
| `complete_phase(phase_number, key_decisions=[...])` | Phase fully done | Phase moved to `completed_phases`; the next upcoming phase becomes current |
| `defer_phase(phase_number, reason)` | Deprioritizing future work | Phase moved to `deferred` |
| `bulk_import_phases(...)` | Seeding many phases at once | Phases added |

### Example: a typical session

```
Session start:
  agent calls get_roadmap()
  → sees: Phase 2 "Auth System", next_action: "Implement JWT refresh token endpoint"

During session:
  agent calls update_phase_status("in_progress")
  agent calls record_decision("chose rotating refresh tokens; ...", file_path="auth.py")
  ... (does the work) ...
  agent calls write_session_log(...)

Session end:
  agent calls update_next_action("Write integration tests for /auth/refresh")
  → roadmap.yaml now has next_action: "Write integration tests for /auth/refresh"

Next session:
  agent calls get_roadmap()
  → immediately knows to write integration tests
```

---

## Manual editing guide

You can always edit `<project-root>/.codevira/roadmap.yaml` directly. The agent will pick up changes on the next `get_roadmap()` call.

### When to edit manually

**Set your actual project phases:**
```yaml
# Replace the auto-generated stub with real phases
current_phase:
  number: 1
  name: "Core API — User Registration"
  status: in_progress
  goal: "Build /users/register and /users/login endpoints with JWT auth"
  next_action: "Start with the database schema (users table)"

upcoming_phases:
  - number: 2
    name: "Core API — Post Management"
    goal: "CRUD endpoints for posts: create, list, update, delete"
    status: pending

  - number: 3
    name: "Frontend — Auth Flow"
    goal: "Login/register UI with token storage and refresh logic"
    status: pending
```

**Roll back a phase:**
```yaml
# Move phase 2 back to current if something went wrong
current_phase:
  number: 2     # Change this back from 3
  ...
```

**Add a hotfix phase:**
```yaml
# Insert emergency fix between phases
upcoming_phases:
  - number: 2
    name: "HOTFIX — Production crash fix"
    goal: "Fix NullPointerException in /payments/checkout"
    status: pending
  - number: 3      # renumber existing phases
    name: "..."
    ...
```

**Record a deferred decision:**
```yaml
deferred:
  - number: 5
    name: "Performance Optimization"
    goal: "Profile and optimize query-heavy endpoints"
    status: deferred
    reason: "Deprioritized for MVP — revisit after launch"
```

### Editing rules

1. **YAML is whitespace-sensitive** — use 2-space indentation consistently
2. **Don't change** `version: "1.0"` — agents check this
3. **Keep `current_phase.number` in sync** — if you manually move phases, update the number
4. **Multi-line strings** — use `>-` for long values to avoid quoting issues:
   ```yaml
   next_action: >-
     Implement the retry logic in payment_service.py,
     then add circuit breaker tests.
   ```

---

## Troubleshooting

### "Roadmap not found" error

Run `codevira init` from your project root (the roadmap is created at `<project-root>/.codevira/roadmap.yaml`), or just call `get_roadmap()`, which creates a stub. If you renamed the project folder before upgrading to 4.3.0 and your old roadmap is missing, see [MIGRATING.md](../MIGRATING.md#upgrading-to-430).

### Roadmap is out of sync with actual progress

Edit `<project-root>/.codevira/roadmap.yaml` directly to set the correct `current_phase.number` and `status`. The agent will read the updated file on the next tool call.

### Agent keeps doing work from a completed phase

The agent missed calling `complete_phase()`. Manually update the roadmap:
```yaml
completed_phases:
  - number: 1
    name: "..."
    status: done
    completed_date: "2025-01-15"

current_phase:
  number: 2
  ...
```

### Roadmap corrupted (YAML parse error)

Run the following to validate (the roadmap is the in-repo `.codevira/roadmap.yaml`):
```bash
python -c "import yaml; yaml.safe_load(open('.codevira/roadmap.yaml'))"
```

If the file is corrupted beyond repair, move it aside (so nothing is lost) and let codevira recreate it:
```bash
mv <project-root>/.codevira/roadmap.yaml /tmp/roadmap.yaml.broken
# the next get_roadmap() call auto-creates a minimal stub
```

### Agent's `next_action` doesn't match what I want

Directly edit the `next_action` field in `<project-root>/.codevira/roadmap.yaml`, or ask the agent:
> "Update next_action to say: [your intent]"

The agent will call `update_next_action()` and save it.

---

## FAQ

**Q: Is the roadmap committed to git?**

Only if you opt in. `.codevira/` is git-ignored by default (per-machine memory). Run `codevira init --shared` to commit it, and the roadmap is then shared with your team like the decision log.

**Q: Can multiple agents update the roadmap concurrently?**

Writes are lock-guarded, so concurrent sessions do not corrupt the file, but two agents can still overwrite each other's *intent* (for example both set `next_action`). With several parallel agents, let one orchestrator manage roadmap state.

**Q: How detailed should phases be?**

Phases work best at the "1–2 day" granularity. Too coarse ("Build the whole auth system") and the agent loses focus. Too fine ("Add one field to the users table") and you'll be managing hundreds of phases. Aim for phases that represent a meaningful, testable milestone.
