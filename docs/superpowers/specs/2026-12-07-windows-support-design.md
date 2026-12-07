# Windows support for Codevira 4.3.0: design

Status: awaiting approval. Date: 2026-12-07.

## Intent

Codevira works on macOS and does not work on Windows. Make it work on Windows,
and make it quick enough there that its hooks are not a nuisance.

## Approaches

| Approach | Trade-off |
|---|---|
| **Fix in place (chosen)** | Keeps one codebase, keeps macOS working, upstream updates still merge. |
| Windows-only fork | Slightly simpler code, but every upstream update becomes a manual merge. |
| Rewrite in Go or Rust | Much faster start, but redoes 36 tools for a core that mostly works. |

## What was found (Windows 11, Python 3.12, unmodified code)

Reproduced:

1. `setup`, and `init` at its AI-tool step, crash: `sys.environ` in `mcp_server/ide_inject.py:261`.
2. `init` and `doctor` crash on cp1252 when output is captured. 40 file reads or writes and 24 subprocess calls rely on the locale encoding.
3. All Claude Code hooks fail: `bash C:\Users\First Last\...` is unquoted, so bash cannot find the script.
4. `C:\`, `C:\Windows`, `Program Files` are accepted as project roots. The test suite wrote `C:\.codevira` because of this.
5. `file_lock` leaves a sentinel behind if a process is killed; every later write waits 5 s, then runs unlocked.
6. Atomic writes fail with "Access is denied" when the target is open. `file_lock` itself holds the target open, which is the likely cause of the compaction and repair test failures.
7. The daemon uses `signal.SIGKILL`, which Windows lacks.
8. Project-relative paths are stored with backslashes in several places, while decisions use forward slashes.
9. The printed MCP config snippet is invalid JSON (unescaped backslashes).
10. About 210 of about 3,590 tests fail. One test worker crashes mid-run (cause unknown).

Read from the code, not yet reproduced: daemon auto-start is macOS-only; the daemon
is spawned without detaching on Windows and looked up with `ps`; the cross-process
index lock is skipped on Windows.

## Goals

1. From an empty profile whose path contains spaces and non-ASCII text, `init`, `setup`, `index`, `doctor`, the MCP tools and the background daemon all work.
2. Claude Code hooks run and a locked decision blocks an edit.
3. No data goes to the wrong place and no write runs unlocked.
4. The test suite passes on Windows. Each skip states why the behaviour cannot exist on Windows.
5. A hook takes under 0.4 s (about 0.85 s today, counting bash). If that is not reached, report the measured number.

## Non-goals

- Rewriting in another language, or adding features beyond Windows parity.
- Removing or changing macOS or Linux behaviour.
- Publishing a package, or opening a pull request upstream.
- The project's 50 ms hook goal: starting Python alone takes about 0.18 s on this machine.

## Would make this a failure

- Tests weakened or skipped just to go green.
- Existing `.codevira` memory rewritten or lost.
- Anything written outside the project and the user's profile.

## Design

**Hooks.** A new `codevira engine hook <Event>` command does in Python what the
bash wrappers do: honour the disable switches, never block on a tooling failure,
pass through exit code 2. On Windows `setup` registers it in exec form
(`"command": "<path to codevira.exe>", "args": [...]`), so no shell is involved
([hooks docs](https://code.claude.com/docs/en/hooks)). Re-running `setup` replaces
the old broken entries. `doctor`, `hooks` admin and `uninstall` must recognise the
new entries, since they currently match on the text `codevira-`. The minimum
Claude Code version for exec form is not documented; verify on the installed one.
macOS and Linux keep their bash scripts.

**Text encoding.** UTF-8 stated on every file and subprocess call. Console and
pipe streams switched to UTF-8 at CLI entry. Files that an older Windows run may
have written as cp1252 are still readable. A test keeps new locale-dependent
calls from being added.

**Locking and saving.** One lock helper using the Windows OS lock (released
automatically if the process dies), used by both `file_lock` and the index lock.
It never holds the target file open, and its lock files never show in
`git status`. Atomic replace retries briefly when another program has the file
open, then fails with a clear message.

**Paths.** Project-relative paths are stored with forward slashes. Existing
backslash entries are normalised when read; the decision log is not rewritten.
The code index is a cache and may be rebuilt. Drive roots, share roots, Windows,
Program Files, ProgramData, `C:\Users` and the profile folder are refused as
projects, ignoring letter case.

**Daemon.** Process checks and stopping use Windows APIs. The daemon starts
detached with no console window. Stopping must not lose buffered records.
Auto-start uses a per-user Task Scheduler task needing no admin rights; if that
turns out to need admin, stop and ask.

**Smaller items.** Valid JSON in printed snippets. LF line endings for shell
scripts via `.gitattributes`. Check where the Microsoft Store build of Claude
Desktop reads its config, and write there (unverified; this machine has no
config file yet).

**Speed.** Import only what a hook needs. Measure server start (about 4.5 s,
mostly the third-party `mcp` package) and cut what is ours; no number promised.

**CI.** Add a Windows job to `.github/workflows/ci.yml`.

## How the work is done

- On a local branch `windows-support`, one commit per fix, nothing pushed.
- Each fix starts with a failing test.
- Order: crashes, hooks, data safety (roots, locks, paths), encoding, daemon, speed, remaining tests.
- Tests run with a redirected profile and temp folder, followed by a check of `C:\` for stray folders.

## Needs separate permission

- Creating a real scheduled task on this machine to verify auto-start.
- Replacing the installed codevira 4.1.0 or editing real editor configs.

## Not verifiable here

macOS and Linux behaviour: no machine or Linux distribution is available. The
existing CI would cover both if the branch were pushed to a fork.

## Left to the builder

Module layout, lock file location, how the daemon is asked to stop, and how
failing tests are split between product bugs and tests that assume POSIX.
