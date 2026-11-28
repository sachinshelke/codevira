# IDE config hygiene — stray / wrong / temp codevira entries

This covers the class of problem where codevira shows up in an IDE bound to the
**wrong project**, a **deleted/temporary directory**, or where **ghost projects**
accumulate in `~/.codevira/projects/`. Your real memory is never lost by any of
this — it lives in each project's in-repo `.codevira/` — but the *binding* can be
wrong until you clean the config.

---

## Symptoms

- "codevira works in the chat, but I can't see it in the IDE's connector list."
- A session returns **another project's** decisions, or an empty roadmap.
- Claude Desktop's codevira points at a path like
  `/private/var/folders/.../T/tmp.XXXX/…` that no longer exists.
- `~/.codevira/projects/` fills with `…_T_tmp…`, `…pytest…`, or
  `…cv-isolated…` directories you never created.
- (Before 4.3.0) one `…_worktrees_…` directory per git worktree. Since 4.3.0 a
  linked worktree is not a project: its caches live under the main project's
  `worktrees/` folder and the server cleans up stale ones itself, once a day
  (see `CHANGELOG.md` 4.3.0). Older leftovers are removed on the first start
  after upgrading; the removal manifest is written to
  `~/.codevira/logs/prune-<time>.json`.

## Root cause

`codevira init` and `codevira setup` **auto-inject** codevira into *every*
detected IDE's MCP config (Claude Code, Claude Desktop, Cursor, Antigravity;
Codex too when the shared daemon is in use). So if `init` runs
in a **throwaway or temporary directory** — a scratch repo, a test harness, a
`mktemp` dir — it writes a real entry into your real IDE configs pointing at that
throwaway path, and registers a project dir under `~/.codevira/projects/`. When
the throwaway directory is later deleted, the entry is left pinned to a path that
no longer exists.

**What each client gets today.** Claude Desktop and Antigravity cannot tell
codevira which project is open, so each project gets its **own pinned entry**
(`codevira-<project>`, `--project-dir <folder>`), and several run in parallel at
the cost of a longer tool list. Claude Code gets a project-scoped pinned entry
under `~/.claude.json` (`projects[<folder>].mcpServers`). Cursor gets one
`codevira` entry in `~/.cursor/mcp.json` that binds per project. With the opt-in
shared daemon (`codevira setup --daemon`), every client gets an HTTP entry whose
`X-Codevira-Project` header (or, for Claude Desktop, `connect --project <folder>`)
names the folder. Either way each project reads its **own** memory; a stray
entry only points a client at a folder that is gone or at the wrong one.

> `codevira register-all` is the repair command and writes a different shape
> for Claude Desktop: **one** dynamic `codevira` entry with no `--project-dir`
> and `CODEVIRA_IDE=claude_desktop`, which binds per tool call from the call's
> file path (so Desktop does not load one server per project). Both shapes are
> valid; do not "fix" one into the other by hand.

> Prevention: don't run `codevira init` in scratch/temp directories. If you must,
> run it with the IDE injection disabled: `codevira init --no-inject`.

---

## 1. Detect what's stray

Scan every surface for codevira entries that point at a temp/nonexistent path:

```bash
python3 - <<'PY'
import json, pathlib, re
TEMP = re.compile(r'/(private/)?(var/folders|tmp)/')
home = pathlib.Path.home()
surfaces = {
    "Claude Desktop":       home/"Library/Application Support/Claude/claude_desktop_config.json",
    "Claude Code":          home/".claude.json",
    "Cursor":               home/".cursor/mcp.json",
    "Antigravity shared":   home/".gemini/config/mcp_config.json",
    "Antigravity per-app":  home/".gemini/antigravity/mcp_config.json",
}
for label, p in surfaces.items():
    if not p.is_file():
        print(f"{label}: (missing)"); continue
    d = json.loads(p.read_text())
    def check(scope, servers):
        for k, v in (servers or {}).items():
            if "codevira" not in k.lower(): continue
            args = " ".join(map(str, v.get("args") or []))
            hdr = (v.get("headers") or {}).get("X-Codevira-Project", "")  # shared-daemon entry
            if "connect" in args and "--project" in args:                  # Desktop daemon bridge
                hdr = args.split("--project", 1)[1].strip().split()[0]
            pins = [hdr] if hdr and not hdr.startswith("$") else []
            if "--project-dir" in args:
                pins.append(args.split("--project-dir", 1)[1].strip().split()[0])
            dead = bool(TEMP.search(args + " " + hdr)) or any(not pathlib.Path(x).exists() for x in pins)
            print(f"  {'STRAY' if dead else 'ok   '} [{label}/{scope}] {k} -> {args or hdr or '(bare/dynamic)'}")
    check("top", d.get("mcpServers"))
    for proj, pd in (d.get("projects") or {}).items():   # Claude Code project scope
        check(proj[-30:], (pd or {}).get("mcpServers"))

# ghost project dirs in the central home
import glob
print("\nGhost project dirs (source path gone):")
n = 0
for meta in glob.glob(str(home/".codevira/projects/*/metadata.json")):
    op = json.loads(open(meta).read()).get("original_path", "")
    if op and not pathlib.Path(op).exists():
        print("  ", pathlib.Path(meta).parent.name); n += 1
print(f"  ({n} ghost(s))" if n else "  (none)")
PY
```

## 2. Fix it

### The safe, built-in way

```bash
# Remove ONE project's entries (all IDE surfaces) + its central data dir.
# Works even if the directory is already gone — it matches on the path.
codevira untrack "/private/var/folders/.../T/tmp.XXXX/proj"

# Sweep ghost project dirs whose source no longer exists.
codevira prune --ghosts        # add -y to skip the prompt

# Re-check the machine end to end.
codevira doctor
```

### Claude Desktop specifically

`codevira untrack <path>` (above) already removes that project's Desktop entry.
To do it by hand, remove the stray entry **by its key** (`codevira-<project>`
for pinned entries, `codevira` for the single dynamic entry `register-all`
writes). Back the file up first:

```bash
CFG="$HOME/Library/Application Support/Claude/claude_desktop_config.json"
cp "$CFG" "$CFG.bak-$(date +%Y%m%d-%H%M%S)"

# Remove ONE entry by key (edit KEY first):
python3 - "$CFG" "codevira-throwaway-project" <<'PY'
import json, sys
p, key = sys.argv[1], sys.argv[2]
d = json.load(open(p))
removed = d.get("mcpServers", {}).pop(key, None)
json.dump(d, open(p, "w"), indent=2)
print("removed" if removed else "no such key:", key)
PY
```

To get a correct entry back for a real project, run `codevira setup` (or
`codevira init`) inside it. That writes a pinned `codevira-<project>` entry
and does not disturb the entries of other projects. Use
`codevira init --no-inject` only when you want the in-repo memory scaffold
without touching any IDE config.

Then **fully quit and reopen** the IDE so it re-reads the config.

## 3. Verify

```bash
codevira doctor        # see: committed_memory, claude_binding_conflict, ghost_projects, mcp_running_versions, registry_rows
```

All checks green (or only informative warnings) means the machine is clean.

---

## What is NOT affected

- **Your decisions / sessions / skills.** They live in each project's in-repo
  `.codevira/` and are read from there regardless of a wrong IDE pin.
- **Other projects.** Removing a stray entry only removes that one entry;
  `codevira untrack` and the manual snippets here are scoped to a single
  project/key and never touch the others.
- Every edit above backs the file up first (`.bak-<timestamp>`); restore with
  `cp <file>.bak-… <file>` if anything looks wrong.
