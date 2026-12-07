# Windows Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans (inline). Steps use checkbox (`- [ ]`) syntax.

**Goal:** Codevira 4.3.0 works on Windows, with no change in macOS or Linux behaviour.

**Architecture:** Add three small platform modules (console streams, OS file locks, process control) and route existing callers through them. Windows branches are selected by `sys.platform == "win32"`; POSIX code paths stay as they are.

**Tech Stack:** Python 3.10+ stdlib (`ctypes`), pytest. No new runtime dependencies.

**Spec:** `docs/superpowers/specs/2026-12-07-windows-support-design.md`

## Global Constraints

- Branch `windows-support`; one commit per fix; nothing pushed.
- Each fix starts with a failing test.
- No new runtime dependency. `ruff==0.15.14` clean (`python -m ruff check mcp_server indexer`).
- Existing `.codevira` memory is never rewritten or lost; nothing written outside the project and the user profile.
- No test weakened or skipped to go green; each skip states why the behaviour cannot exist on Windows.
- Tests run through the sandbox runner (redirected `USERPROFILE`, `APPDATA`, `TEMP`), then `C:\` is checked for `.codevira*`.
- Ask before: creating a real scheduled task, replacing the installed 4.1.0, editing real editor configs.
- Hook target: under 0.4 s.

## Review Focus

1. User or project path with spaces and non-ASCII (`C:\Users\José Núñez\`): hooks still launch and match the file (Task 2).
2. Re-running `setup` over old `bash C:\...` entries: replaced, not duplicated; other people's hooks untouched (Task 2).
3. Project path given with different letter case, trailing separator or `\\?\` prefix: same guard result (Task 3).
4. Another program holds the file for longer than the retry window: clear error, original file intact (Task 4).
5. A file written as cp1252 by an older Windows run: still readable, not truncated (Task 6).

---

### Task 1: Crashes on first contact

**Files:** Create `mcp_server/_console.py`; modify `mcp_server/ide_inject.py:261`, `mcp_server/cli.py` (`main`, snippet printer near line 520), `mcp_server/__main__.py`, `indexer/index_codebase.py` (`__main__` block); test `tests/test_windows_first_contact.py`.

**Interfaces:** Produces `mcp_server._console.ensure_utf8_streams() -> None` (reconfigures stdin, stdout, stderr to UTF-8 with `errors="replace"`; no-op on streams without `reconfigure`).

- [ ] Tests: `test_claude_desktop_path_on_windows` (patch `sys.platform="win32"`, `APPDATA`; result is `APPDATA/Claude/claude_desktop_config.json`); `test_cli_survives_cp1252_pipes` (subprocess `python -m mcp_server doctor` with `PYTHONIOENCODING=cp1252`, `PYTHONUTF8=0`: no `UnicodeEncodeError`, `summary:` in output); `test_printed_mcp_snippet_is_valid_json` (command `C:\a b\codevira.exe` round-trips through `json.loads`).
- [ ] Run: fail. Implement: `os.environ`; call `ensure_utf8_streams()` first in each entry point; build the snippet with `json.dumps`. Run: pass. Commit `fix: Windows first-contact crashes`.

### Task 2: Claude Code hooks without bash

**Files:** Create `mcp_server/hook_runner.py`, `mcp_server/claude_hook_entries.py`; modify `cli.py` (`main` fast path), `setup_wizard.py` (`_plan_hook_steps`, `_install_hook_registrations`), `cli_hooks_admin.py`, `cli_uninstall.py`; test `tests/test_windows_hooks.py`.

**Interfaces:**
- `hook_runner.run(event: str) -> int`: honours `CODEVIRA_ENGINE=0` and `~/.codevira/engine.disabled`; registers policies; captures stdout of `claude_code_hooks.handle`; non-JSON or any exception gives `{"continue": true}` and 0; exit 2 and stderr pass through.
- `claude_hook_entries.is_codevira_hook(hook: dict) -> bool`: true for `command` containing `codevira-`, or a codevira executable with `args[:2] == ["engine","hook"]`, or python with `args[:4] == ["-m","mcp_server","engine","hook"]`.
- `claude_hook_entries.build_hook(event: str, cmd_path: str, python_exe: str) -> dict`: `{"type":"command","command":<exe>,"args":["engine","hook",event]}`; python fallback prefixes `["-m","mcp_server"]`.
- CLI: `codevira engine hook <Event>`.

- [ ] Tests: runner allows on disabled switch, garbage handler output and raised exception; returns 2 with reason for a locked decision on a non-ASCII path sent as UTF-8 bytes to `[cmd, *args]` with no shell, from a profile path containing a space; `setup` on `win32` writes exec-form entries and no `.sh` files; re-run is `no_change`; old `bash C:\...codevira-stop.sh` entry replaced while a foreign hook survives; `hooks uninstall` and `uninstall` remove exec-form entries only; on `darwin` the registration is byte-identical to today's.
- [ ] Run: fail. Implement. Run new tests plus `tests/test_setup_wizard.py`, `tests/test_cli_uninstall.py`, `tests/test_hook_resilience.py`: pass. Commit.

### Task 3: Refuse system folders as projects

**Files:** Modify `mcp_server/paths.py` (`is_invalid_project_root`); test `tests/test_windows_roots.py`.

**Interfaces:** Signature unchanged: `is_invalid_project_root(p: Path) -> str | None`.

- [ ] Tests (Windows only): refused for drive root of every form (`C:\`, `c:/`, `\\?\C:\`), UNC share root, `%SystemRoot%` and any descendant, `%ProgramFiles%`, `%ProgramFiles(x86)%`, `%ProgramData%`, the parent of the profile, the profile in other letter case; accepted for `C:\DEVLOP\x`, a folder under the profile, a folder under `%TEMP%`. Test discovery from a marker-less folder never returns the drive root.
- [ ] Fail, implement, pass. Commit.

### Task 4: Locks and atomic saves

**Files:** Create `mcp_server/storage/oslock.py`; modify `storage/atomic.py`, `indexer/index_codebase.py` (`_open_index_lock`, `_take_index_lock`); test `tests/storage/test_windows_locks.py`.

**Interfaces:**
- `oslock.try_lock(fd: int, *, exclusive: bool = True) -> bool` and `oslock.unlock(fd: int) -> None` (`LockFileEx`/`UnlockFileEx` on Windows, `fcntl.flock` elsewhere).
- `oslock.lock_path_for(target: Path) -> Path`: Windows sidecar in `<project>/.codevira-cache/locks/` when the target is under a project's `.codevira*`, else beside the target with suffix `.oslock`.
- `atomic.replace_with_retry(src, dst, *, timeout: float = 3.0) -> None`.

- [ ] Tests: killed lock holder leaves next acquisition under 0.5 s; two processes doing 25 locked increments each end at 50; locked read-modify-replace of the same file succeeds; `git status` shows no lock file; replace succeeds when a reader closes within the window; when it never closes, raises `PermissionError` naming the file, original intact, no temp left; index lock excludes a second process.
- [ ] Fail, implement, pass. Run `tests/storage`, `tests/test_repair_ids.py`. Commit.

### Task 5: Forward-slash project paths

**Files:** Modify `indexer/imports.py`, `indexer/index_codebase.py`, `indexer/graph_generator.py`, `indexer/exclusions.py`, `mcp_server/engine/signals.py`, `mcp_server/engine/policies/decision_lock.py`, `mcp_server/tools/graph.py`; test `tests/test_windows_paths_posix.py`.

**Interfaces:** Every project-relative path stored or returned uses `/`. Caller input with `\` is accepted.

- [ ] Tests: indexing `src/a.py` importing `src/b.py` stores both with `/`; `get_impact("src\\b.py")` and `get_impact("src/b.py")` give the same non-empty result; a decision stored with `src\\a.py` still locks an edit to `src/a.py`; a graph.db holding backslash rows is rebuilt by the next incremental index.
- [ ] Fail, implement (`.as_posix()` at the sources, normalise on read), pass. Commit.

### Task 6: UTF-8 everywhere

**Files:** Modify the 64 call sites listed by an AST scan; test `tests/test_windows_encoding_guard.py`.

**Interfaces:** `mcp_server.storage.atomic.read_text_tolerant(path: Path) -> str` (UTF-8, falling back to cp1252).

- [ ] Tests: AST guard over `mcp_server/` and `indexer/` finds no text-mode `open`/`read_text`/`write_text`/`fdopen` or `subprocess` `text=True` without `encoding`; roadmap round-trips `“quotes” → ✓` under `PYTHONUTF8=0`; a cp1252 roadmap and playbook read back whole.
- [ ] Fail, implement (`encoding="utf-8"`, `errors="replace"` for subprocess output), pass. Commit.

### Task 7: Windows process control

**Files:** Create `mcp_server/_procs.py`; modify `daemon_lifecycle.py`, `daemon_client.py`, `update_check.py`, `_mcp_registry.py`; test `tests/test_windows_procs.py`.

**Interfaces:** `_procs.pid_alive(pid: int) -> bool` (Windows: `OpenProcess` + exit code; never `os.kill(pid, 0)`); `_procs.command_line(pid: int) -> str`; `_procs.detached_popen_kwargs() -> dict` (Windows: `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`; POSIX: `start_new_session=True`); `_procs.terminate(pid: int, *, force: bool = False) -> None`.

- [ ] Tests: live child alive, exited child dead; command line contains its marker argument; detached child outlives its parent; no `signal.SIGKILL` reference left on a Windows path.
- [ ] Fail, implement, pass plus `tests/test_daemon_lifecycle.py`. Commit.

### Task 8: Daemon stop and auto-start

**Files:** Modify `daemon.py`, `daemon_lifecycle.py`, `daemon_service.py`; test `tests/test_windows_service.py`.

**Interfaces:** Authenticated `POST /shutdown` on the loopback daemon (same bearer token) so buffered records flush; `ServiceCtl` on `win32` implements the same methods (`installed`, `loaded`, `bootstrap`, `bootout`, `kickstart`, `install`, `uninstall`) with `schtasks`, using the injected runner.

- [ ] Tests: `/shutdown` without token is 401, with token the process exits 0 and removes `daemon.json`; `stop` falls back to terminate when unresponsive; with a fake runner, `install` produces task XML with a per-user logon trigger, `LeastPrivilege`, quoted executable; `darwin` plist output unchanged.
- [ ] Fail, implement, pass. Commit. Verify a real task only after permission.

### Task 9: Claude Desktop (Store build)

**Files:** Modify `ide_inject.py` (`_claude_desktop_config_path`); test in `tests/test_windows_first_contact.py`.

- [ ] Confirm the Store build's config location from the vendor's or MCP documentation. Test: when `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude` exists and `%APPDATA%\Claude` has no config, the package path is returned; otherwise `%APPDATA%`. If it cannot be confirmed, skip and report.

### Task 10: Speed

**Files:** Modify `mcp_server/__init__.py`, `engine/__init__.py`, `engine/policies/*`, `hook_runner.py` as the profile directs; test `tests/test_windows_hooks.py`.

- [ ] Measure with `-X importtime`. Test: importing the hook path does not import `mcp`, `uvicorn`, `starlette`, `pydantic`. Make heavy imports lazy. Record before and after for hook and server start. Commit.

### Task 11: Line endings, remaining failures, CI

**Files:** Modify `.gitattributes`, `.github/workflows/ci.yml`, tests; `README.md`, `CHANGELOG.md`.

- [ ] `*.sh text eol=lf`; same for `scripts/codevira-memory`. Renormalise.
- [ ] Run the full suite; for each failure decide product bug (failing test already exists, fix code) or POSIX assumption (fix the test's expectation, or skip with reason). Find the crashed worker.
- [ ] Add a `windows-latest` job running ruff, unit and e2e tests with plain `python -m` commands.
- [ ] Document Windows install and limits. Commit.

### Task 12: End-to-end verification

- [ ] From an empty profile with spaces and non-ASCII: `init`, `setup`, `index`, `doctor`, hooks block a locked edit, MCP tools, daemon start/stop. Full suite. No stray folders on `C:\`. Report measured numbers and what stayed unverified.
