"""
fix_history.py — track "this code is the fix for bug X" so Hero 2
(Anti-Regression Memory) can warn / block when AI proposes to revert it.

Sources of fix records (Week-2 wires both; Week-1 just supports manual):

  1. Manual: ``codevira fix-noted`` CLI flag the user adds after a hand-fix.
  2. Git log: commits whose subject matches /^fix(.*)?:|^bug(.*)?:|fixes
     #\\d+/i — backfilled on `codevira hooks install` and on user demand.

Storage: a small SQLite database at ``<data_dir>/graph/fixes.db`` —
separate from the main graph.db so a corrupted fix history can be wiped
without hurting other state.

Public API:

    record_fix(project_root, file, lines, description, source, commit_sha=None)
    lookup(project_root, file_path) -> list[FixRecord]
    is_revert(proposed_diff: str, fix: FixRecord) -> bool

Week-1 deliverable: minimal record + lookup. Empty lookup is fine; Hero 2
just won't fire until git scanning lands.
"""

from __future__ import annotations

import re as _re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from mcp_server._relpath import to_posix


@dataclass(frozen=True)
class FixRecord:
    """One recorded fix.

    Attributes:
        id: row id in the SQLite DB
        file_path: project-relative path the fix touches
        line_start: starting line of the fix region (1-indexed)
        line_end: end line (inclusive) of the fix region
        description: human-readable description ("connection retries
            weren't decrementing counter, fixed by adding -=1 in finally")
        source: ``"manual"`` (user flagged) or ``"git"`` (commit subject)
        commit_sha: git commit SHA if source=="git"; None otherwise
        recorded_at: epoch seconds when fix was recorded
    """

    id: int
    file_path: str
    line_start: int
    line_end: int
    description: str
    source: str
    commit_sha: str | None = None
    recorded_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "file_path": self.file_path,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "description": self.description,
            "source": self.source,
            "commit_sha": self.commit_sha,
            "recorded_at": self.recorded_at,
        }


# ----------------------------------------------------------------------
# Storage helpers — open a per-project fixes.db on demand. Connections
# are cached per project_root for the life of the process.
#
# Thread-safety has TWO layers:
#
#   1. ``_conn_cache_lock`` — serializes READ + WRITE of ``_conn_cache``.
#      Without it, concurrent ``_connect`` calls race on the
#      get → check → connect → set sequence and create N distinct
#      connection objects.
#
#   2. ``_db_lock`` (per-cache-entry, returned by ``_connect_locked``) —
#      serializes execute+commit pairs on the SAME connection. Python's
#      ``sqlite3`` Connection only serializes result-fetching internally;
#      it does NOT serialize transaction boundaries. Concurrent
#      ``execute(INSERT)+commit`` calls on a shared connection raise
#      ``OperationalError("cannot start a transaction within a
#      transaction")`` and ``InterfaceError`` (caught by Week-2 R3
#      concurrent-stress test). All public functions that mutate the DB
#      MUST acquire ``_db_lock`` for the entire execute+commit block.
# ----------------------------------------------------------------------

_conn_cache: dict[Path, sqlite3.Connection] = {}
# Per-DB write locks — one entry per project_root. Lookup is protected
# by ``_conn_cache_lock``; the lock itself is held by the caller across
# their execute+commit.
_db_locks: dict[Path, threading.RLock] = {}
# RLock (reentrant) instead of plain Lock — defensive against future code
# paths that nest _connect calls (e.g., a policy that needs fixes for
# multiple files could hit a cascade). Plain Lock would deadlock on
# same-thread reentry; RLock allows it. (Round-2 QA finding P2 #5.)
_conn_cache_lock = threading.RLock()


def _db_path(project_root: Path) -> Path:
    """Resolve the fixes.db location for a project.

    A linked git worktree shares its main checkout's history (it is the same
    repo), so it never gets a directory of its own.
    """
    from mcp_server.paths import fix_history_db_path

    return fix_history_db_path(project_root)


def _store_may_be_created(project_root: Path) -> bool:
    """True when a read may open (and so create) this project's fixes.db.

    Yes if it already exists, or the project is opted in; no for a project
    codevira was never initialised in. Fails open: an unexpected error here
    must not silence the Anti-Regression read.
    """
    try:
        if _db_path(project_root.resolve()).is_file():
            return True
        from mcp_server.opt_in import activation_allowed

        return activation_allowed(project_root)
    except Exception:  # noqa: BLE001
        return True


def _connect_locked(project_root: Path) -> tuple[sqlite3.Connection, threading.RLock]:
    """Return (connection, db_lock) for the project. Caller MUST acquire
    db_lock around any execute+commit that mutates the DB.

    Internal — public callers use the convenience ``_connect`` and the
    matching db_lock returned alongside.
    """
    pr = project_root.resolve()
    with _conn_cache_lock:
        cached = _conn_cache.get(pr)
        if cached is not None:
            lock = _db_locks[pr]  # invariant: paired with cache entry
            return cached, lock
        # A moved/renamed project must not mint a fixes.db under its old key.
        from mcp_server.paths import require_project_root

        require_project_root(pr)
        db_path = _db_path(pr)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # 5-second busy_timeout: another process holding the DB lock
        # gets a chance to commit before we ETIMEDOUT. Single-developer
        # workload rarely sees > 5s contention; CI parallel jobs and
        # `codevira budget history` from one terminal while a session
        # is active in another both fall well under this.  (Week-2 R4
        # finding A2 — fixes.db had no WAL/timeout, so two processes
        # raised "database is locked" without retry.)
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        # WAL mode lets readers proceed while a writer is active and
        # supports many concurrent readers per file.  PRAGMA returns a
        # row; we discard it.
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")  # WAL-safe, ~3x faster
        except sqlite3.Error:
            # WAL is best-effort — older SQLite or read-only filesystem
            # falls back to journal mode without breaking anything.
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fixes (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path    TEXT NOT NULL,
                line_start   INTEGER NOT NULL,
                line_end     INTEGER NOT NULL,
                description  TEXT NOT NULL,
                source       TEXT NOT NULL CHECK(source IN ('manual', 'git')),
                commit_sha   TEXT,
                recorded_at  REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fixes_file ON fixes(file_path)")
        conn.commit()
        lock = threading.RLock()
        _conn_cache[pr] = conn
        _db_locks[pr] = lock
        return conn, lock


# Note: a backwards-compat ``_connect()`` shim was REMOVED in Week-2 R4.
# Returning the connection without its paired lock made it trivially
# easy to reintroduce the R3 concurrency bug. All public functions go
# through ``_connect_locked`` and hold the lock around execute+commit.


# ----------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------


def record_fix(
    project_root: Path,
    file_path: str,
    line_start: int,
    line_end: int,
    description: str,
    *,
    source: str = "manual",
    commit_sha: str | None = None,
) -> int:
    """Record a fix. Returns the new row id.

    ``source`` must be ``"manual"`` or ``"git"``.
    """
    file_path = to_posix(file_path)
    if source not in ("manual", "git"):
        raise ValueError(f"source must be 'manual' or 'git', got {source!r}")
    if source == "git" and not commit_sha:
        raise ValueError("commit_sha required for source='git'")
    if line_end < line_start:
        raise ValueError(f"line_end ({line_end}) < line_start ({line_start})")

    import time

    conn, db_lock = _connect_locked(project_root)
    # Hold lock across execute+commit. Without this, concurrent record_fix
    # calls collide on the implicit BEGIN+COMMIT (Week-2 R3 finding).
    with db_lock:
        cur = conn.execute(
            """
            INSERT INTO fixes
              (file_path, line_start, line_end, description, source, commit_sha, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_path,
                line_start,
                line_end,
                description,
                source,
                commit_sha,
                time.time(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)


def lookup(project_root: Path, file_path: str | Path) -> list[dict[str, Any]]:
    """Return fixes touching ``file_path``, newest first.

    Path is normalized to project-relative if it falls under project_root.
    Empty list if no fixes recorded yet (the common case until Week 2's
    git-scanning work).

    v3.7.0 fix (D): before reading, opportunistically refresh the git
    fix-history if HEAD advanced (throttled). The startup scan alone goes
    stale in a long-lived MCP process, so the Anti-Regression hero — which
    reads through this function — would miss ``fix:`` commits made after boot
    until a restart. Self-freshening on read closes that gap without a
    perpetual timer thread.
    """
    # A READ must not mint the project's data dir: for a project nobody ran
    # `codevira init` in, the first lookup used to create
    # ~/.codevira/projects/<key>/graph/fixes.db -- the "ghost" dirs.
    if not _store_may_be_created(project_root):
        return []
    _maybe_refresh_on_read(project_root)

    if isinstance(file_path, Path):
        try:
            rel = file_path.resolve().relative_to(project_root.resolve()).as_posix()
        except ValueError:
            rel = str(file_path)
    else:
        rel = to_posix(str(file_path))

    try:
        conn, db_lock = _connect_locked(project_root)
        # Even SELECT-only paths must serialize on the shared connection —
        # a concurrent writer could leave the connection mid-transaction
        # and the read fails with InterfaceError (Week-2 R3 finding).
        with db_lock:
            rows = conn.execute(
                """
                SELECT id, file_path, line_start, line_end, description,
                       source, commit_sha, recorded_at
                FROM fixes
                WHERE file_path = ?
                ORDER BY recorded_at DESC, id DESC
                """,
                (rel,),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


#: Maximum size of a proposed change we'll analyze. Anything bigger is
#: a sign the AI is working with a generated/data file, not source code;
#: bail to False rather than burn CPU. (Round-2 QA finding P2 #3.)
_MAX_CHANGE_BYTES = 100_000


#: Regex for the Claude Code Edit-format envelope. Anchors at line start
#: with re.MULTILINE so embedded ``--- before`` / ``--- after`` lines
#: inside the user's ``old_string`` / ``new_string`` don't break parsing.
#: (Round-2 QA finding P1 #2.) ``re`` is imported at the top of the
#: module as ``_re`` in v3.0.0's ruff cleanup (was a late import that
#: tripped E402).
_EDIT_FORMAT_RE = _re.compile(
    r"^--- before\n(?P<before>.*?)\n^--- after\n(?P<after>.*)\Z",
    _re.DOTALL | _re.MULTILINE,
)


def is_revert(proposed_change: str, fix: FixRecord | dict[str, Any]) -> bool:
    """Heuristic: does ``proposed_change`` move ``fix`` toward the pre-fix state?

    Accepts two input shapes (the wiring layer produces different formats
    for different tools):

      1. **Unified diff** — string containing ``@@ -<line>[,<count>]`` hunk
         headers. Used for git-derived diffs (Week-2 git scanning will
         produce these). Heuristic: hunk header overlaps the fix's line
         range AND a deletion line is present.

      2. **Claude Code Edit format** — string with ``--- before`` and
         ``--- after`` markers (built by ``claude_code_hooks._build_event``
         for Edit/Write tool calls). Heuristic: the ``--- after`` block
         contains text from ``fix.description`` keywords more than
         ``--- before`` does. Word-boundary keyword matching avoids the
         "infinite" matches "reconnection" false-positive.

    For either format, the goal is high-recall / moderate-precision —
    Hero 2's policy presents the warning to the user before blocking, so
    false positives are tolerable. False negatives (missed reverts) are
    the failure mode we minimize.

    Bails to False (not crash) on:
      - Empty/None input
      - Input larger than 100 KB (round-2 QA P2 #3)
      - Malformed format markers
      - Generic descriptions with no actionable keywords

    Week-2 expansion will add: proper diff parsing, content-similarity
    against git pre-fix state, and AST-aware revert detection. This
    Week-1 baseline catches the obvious cases.

    Args:
        proposed_change: a unified-diff string OR Claude Code Edit-format
            string. Empty/None/oversized → False.
        fix: FixRecord or dict-shaped fix record (from ``lookup()``).

    Returns:
        True if the change appears to revert the fix; False otherwise.
    """
    if not proposed_change:
        return False
    if len(proposed_change) > _MAX_CHANGE_BYTES:
        # Don't burn CPU on huge inputs (e.g., AI editing a generated
        # 1 MB JSON file). Conservative bail; Hero 2 can refine later.
        return False

    line_start = (
        fix.line_start if isinstance(fix, FixRecord) else fix.get("line_start", 0)
    )
    description = (
        fix.description if isinstance(fix, FixRecord) else fix.get("description", "")
    ) or ""

    # Format detection: try the strict edit-format regex first; if it
    # matches, dispatch to the edit handler. Otherwise treat as unified
    # diff.
    edit_match = _EDIT_FORMAT_RE.match(proposed_change)
    if edit_match is not None:
        before_block = edit_match.group("before")
        after_block = edit_match.group("after")
        return _is_revert_edit_format(before_block, after_block, description)

    return _is_revert_unified_diff(proposed_change, line_start)


def _is_revert_unified_diff(diff: str, line_start: int) -> bool:
    """Heuristic for unified-diff input.

    True iff the diff's hunk header overlaps the fix's line range AND
    a deletion is present. We use a word-boundary regex so ``@@ -10``
    doesn't match ``@@ -100``.
    """
    range_pattern = _re.compile(rf"@@ -{line_start}(?:,| )")
    has_range = bool(range_pattern.search(diff))
    has_deletion = any(
        line.startswith("-") and not line.startswith("---")
        for line in diff.splitlines()
    )
    return has_range and has_deletion


#: A git object name, and nothing that could be read as an option.
_SHA_RE = _re.compile(r"[0-9a-fA-F]{7,40}")

#: A line shorter than this (``}``, ``pass``, ``else:``) says nothing about a
#: fix on its own, and the same text sits all over most files.
_MIN_FIX_LINE_CHARS = 8

_COMMENT_PREFIXES = ("#", "//", "/*", "*", "--", "<!--")

#: (project root, sha, file) -> the fix's lines. Commits never change.
_added_lines_cache: dict[tuple[str, str, str], frozenset[str]] = {}


def _significant(line: str) -> bool:
    return (
        len(line) >= _MIN_FIX_LINE_CHARS
        and not line.startswith(_COMMENT_PREFIXES)
        and any(ch.isalnum() for ch in line)
    )


def _parse_added_lines(body: str) -> frozenset[str]:
    added: set[str] = set()
    removed: set[str] = set()
    for raw in body.splitlines():
        if raw.startswith(("+++", "---")):
            continue
        if raw.startswith("+"):
            added.add(raw[1:].strip())
        elif raw.startswith("-"):
            removed.add(raw[1:].strip())
    # A line the commit only moved was not what fixed the bug.
    return frozenset(line for line in added - removed if _significant(line))


def added_lines_by_fix(
    project_root: Path, file_path: str, shas: list[str]
) -> dict[str, frozenset[str]]:
    """The lines each fix commit added to ``file_path``, whitespace-stripped.

    These are the ground truth a quiet revert removes: an edited condition,
    or a whole-file write that leaves the guard out, keeps the code (and the
    words) around the fix, so the keyword heuristic cannot see it. One
    ``git log`` covers every sha not already cached. Comment lines, short
    lines and lines the commit only moved are left out.

    Never raises: no repo, no git, an unknown or malformed sha all give an
    empty set for that sha, and the keyword heuristic still runs.
    """
    import subprocess

    root_key = str(project_root)
    result: dict[str, frozenset[str]] = {}
    missing: list[str] = []
    for sha in dict.fromkeys(shas):
        cached = _added_lines_cache.get((root_key, sha, file_path))
        if cached is not None:
            result[sha] = cached
        elif sha and _SHA_RE.fullmatch(sha):
            missing.append(sha)
        else:
            result[sha] = frozenset()
    if not missing:
        return result

    parsed: dict[str, frozenset[str]] = {}
    if (project_root / ".git").exists():
        try:
            proc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(project_root),
                    "log",
                    "--no-walk=unsorted",
                    "--ignore-missing",  # a rebased-away fix must not hide the rest
                    "-p",
                    "--no-color",
                    "--no-ext-diff",
                    "--unified=0",
                    "--format=%x00%H",
                    *missing,
                    "--",
                    file_path,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                for chunk in proc.stdout.split("\x00")[1:]:
                    full_sha, _, body = chunk.partition("\n")
                    for sha in missing:
                        if full_sha.lower().startswith(sha.lower()):
                            parsed[sha] = _parse_added_lines(body)
        except (OSError, subprocess.SubprocessError):
            parsed = {}
    for sha in missing:
        if sha in parsed:  # only what git answered is cached
            _added_lines_cache[(root_key, sha, file_path)] = parsed[sha]
        result[sha] = parsed.get(sha, frozenset())
    return result


def removes_fix_lines(proposed_change: str, fix_lines: frozenset[str]) -> bool:
    """True if a ``--- before / --- after`` change drops a line the fix added.

    A line counts as kept when it is still anywhere in ``after``, so moving or
    re-indenting the guard is not a revert; editing its text is.
    """
    if not fix_lines or not proposed_change:
        return False
    match = _EDIT_FORMAT_RE.match(proposed_change)
    if match is None:
        return False
    before = {line.strip() for line in match.group("before").splitlines()}
    after = {line.strip() for line in match.group("after").splitlines()}
    return any(line in before and line not in after for line in fix_lines)


def _is_revert_edit_format(
    before_block: str, after_block: str, description: str
) -> bool:
    """Heuristic for Claude Code Edit-format input.

    Args:
        before_block: the ``old_string`` (what's being replaced)
        after_block: the ``new_string`` (what's replacing it)
        description: free-text fix description (used to extract keywords)

    The simple intuition: if ``before`` looks like the FIX code and
    ``after`` looks like the BROKEN code, this is a revert. We
    approximate "looks like buggy code" via keyword overlap with the
    fix description, with word-boundary matching to avoid false
    positives like ``"infinite"`` matching ``"reconnection"``.

    Special cases:
      - ``after`` empty and ``before`` non-empty → deletion of fix code
        → revert.
      - ``before`` empty and ``after`` non-empty → addition (NOT a revert).
      - Description has no actionable keywords → can't decide → False.

    Round-2 QA findings P1 #1 and P1 #2 are addressed by the
    word-boundary matching and the regex-based parser respectively.
    """
    before_block = before_block.strip()
    after_block = after_block.strip()

    # Pure deletion of fix code → revert
    if before_block and not after_block:
        return True
    # Pure addition is never a revert
    if after_block and not before_block:
        return False

    # Keyword-overlap heuristic. Strip the verb-y words that describe
    # "fixing"; keep nouns that describe what was buggy.
    skip_words = {
        "fix",
        "fixed",
        "fixes",
        "fixing",
        "bug",
        "bugs",
        "error",
        "errors",
        "issue",
        "issues",
        "the",
        "a",
        "an",
        "to",
        "of",
        "in",
        "on",
        "for",
        "by",
        "with",
        "and",
        "or",
        "but",
        "is",
        "was",
        "were",
        "be",
        "been",
        "being",
        "now",
        "have",
    }
    desc_tokens = {
        t.lower().strip(".,;:!?")
        for t in description.split()
        if t.lower().strip(".,;:!?") not in skip_words and len(t) > 2
    }
    if not desc_tokens:
        return False  # description too generic to make a call

    # Word-boundary regex matching — avoids "infinite" matching inside
    # "reconnection" (round-2 QA P1 #1). re.escape() handles tokens
    # that contain regex metacharacters (e.g., "C++").
    before_hits = 0
    after_hits = 0
    for token in desc_tokens:
        pattern = _re.compile(rf"\b{_re.escape(token)}\b", _re.IGNORECASE)
        if pattern.search(before_block):
            before_hits += 1
        if pattern.search(after_block):
            after_hits += 1

    # If `after` mentions the buggy keywords MORE than `before`, it's
    # likely reverting toward the bug.
    return after_hits > before_hits and after_hits > 0


def reset(project_root: Path) -> None:
    """Tests only — drop the cached connection and delete the DB."""
    pr = project_root.resolve()
    with _conn_cache_lock:
        conn = _conn_cache.pop(pr, None)
        _db_locks.pop(pr, None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    db_path = _db_path(pr)
    if db_path.exists():
        db_path.unlink()


# ----------------------------------------------------------------------
# Git fix-detection (Week 2)
# ----------------------------------------------------------------------

#: Subjects that look like fix commits. Conservative regex — false positives
#: get user-flagged-out via `codevira fix-noted --remove`; false negatives
#: are user-flagged-in via the same command. Hero 2 (Anti-Regression) is
#: the consumer; it presents to the user before blocking, so high recall +
#: moderate precision is the right tradeoff.
_FIX_SUBJECT_RE = _re.compile(
    r"^\s*(?:"
    r"fix(?:\(.*?\))?:"  # `fix:` / `fix(scope):`
    r"|bug(?:\(.*?\))?:"  # `bug:` / `bug(scope):`
    r"|hotfix(?:\(.*?\))?:"  # `hotfix:`
    r"|fixes?\s+#\d+"  # `fixes #123`, `fix #123`
    r"|closes?\s+#\d+"  # `closes #123`
    r"|resolves?\s+#\d+"  # `resolves #123`
    r")",
    _re.IGNORECASE,
)


def scan_git_log(
    project_root: Path,
    *,
    max_commits: int = 1000,
    skip_already_recorded: bool = True,
) -> dict[str, Any]:
    """Scan the project's git log for fix commits and record them.

    Walks recent commits (newest first, up to ``max_commits``) and matches
    each subject against patterns that indicate a fix (``fix:``, ``bug:``,
    ``fixes #N``, etc.). For each match, records all files touched by the
    commit as fixes. Idempotent: skips commit SHAs already recorded
    (by default) so re-running is cheap.

    Notes on the line-range heuristic:
      - We don't have per-line precision yet — we record line_start=0,
        line_end=0 as a sentinel meaning "whole file". Hero 2 (Anti-
        Regression) treats whole-file fixes as a coarse signal and
        prefers manually-recorded fixes (which DO carry line ranges).
      - Week 8's Hero 2 sprint will add diff-level precision (parsing
        ``git show <sha> --unified=0`` to extract per-hunk ranges).

    Args:
        project_root: project root (must be a git repo)
        max_commits: cap how many commits to walk (default 1000 ~ 6mo
            of activity for most projects)
        skip_already_recorded: if True, skip commits whose SHA is already
            in the fix history (default True; pass False to force re-scan)

    Returns:
        Dict with summary counts:
            {"commits_scanned": N, "commits_matched": M,
             "fixes_recorded": K, "skipped_already_recorded": S}

        Returns ``{"error": "..."}`` if the project is not a git repo or
        ``git`` binary is missing — never raises (this is the shape Hero 2
        and ``codevira fix-noted`` consume).
    """
    import subprocess

    pr = project_root.resolve()
    summary = {
        "commits_scanned": 0,
        "commits_matched": 0,
        "fixes_recorded": 0,
        "skipped_already_recorded": 0,
    }

    # Verify project is a git repo
    if not (pr / ".git").exists():
        return {**summary, "error": "not a git repo (no .git directory)"}

    # Run git log; format = SHA \t subject \t files-changed (one per line
    # with --name-only). We use a NUL separator to be safe with unusual
    # subjects (Unicode, embedded tabs).
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(pr),
                "log",
                f"-{max_commits}",
                "--pretty=format:%H%x00%s",
                "--name-only",
                "--no-merges",  # merge commits rarely contain real fixes
                "-z",  # NUL separator between commits
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        return {**summary, "error": f"git invocation failed: {e}"}

    if result.returncode != 0:
        return {
            **summary,
            "error": f"git log returned {result.returncode}: {result.stderr.strip()[:200]}",
        }

    # Pre-fetch already-recorded SHAs to skip
    recorded_shas: set[str] = set()
    if skip_already_recorded:
        try:
            conn, db_lock = _connect_locked(pr)
            with db_lock:
                rows = conn.execute(
                    "SELECT DISTINCT commit_sha FROM fixes WHERE commit_sha IS NOT NULL"
                ).fetchall()
            recorded_shas = {r["commit_sha"] for r in rows}
        except sqlite3.Error:
            recorded_shas = set()

    # Parse the git output. With -z, commit-blocks are separated by NUL.
    # Inside a commit block: SHA\x00subject\nfile1\nfile2\n...\x00 (NUL terminates the block).
    raw = result.stdout
    if not raw:
        return summary

    blocks = raw.split("\x00\x00")  # double-NUL separates commits in some git versions
    if len(blocks) == 1:
        # Single NUL separator (older git versions)
        # Each commit looks like: SHA\x00subject\nfile1\nfile2\n
        # Then \x00 separates from next commit
        parts = raw.split("\x00")
        # Reassemble into blocks of 2: [SHA, subject+files]
        blocks = []
        i = 0
        while i + 1 < len(parts):
            blocks.append(parts[i] + "\x00" + parts[i + 1])
            i += 2

    for block in blocks:
        block = block.strip("\x00\n")
        if not block:
            continue
        parts = block.split("\x00", 1)
        if len(parts) != 2:
            continue
        sha = parts[0].strip()
        rest = parts[1]
        # rest = "subject\nfile1\x00file2\x00..." — with -z git ends each
        # file name with NUL, so a multi-file commit's names must be split on
        # NUL too, or they are recorded as one path no lookup ever matches.
        subject, _, file_part = rest.partition("\n")
        subject = subject.strip()
        files = [f.strip() for f in _re.split(r"[\x00\n]", file_part) if f.strip()]

        if not sha or not subject:
            continue

        summary["commits_scanned"] += 1

        # Skip if already recorded
        if sha in recorded_shas:
            summary["skipped_already_recorded"] += 1
            continue

        # Match the subject against fix patterns
        if not _FIX_SUBJECT_RE.search(subject):
            continue

        summary["commits_matched"] += 1

        # Record one fix per file touched by the commit. line_start=0,
        # line_end=0 is the "whole file" sentinel — Hero 2 will treat
        # this as a soft signal vs. line-precise manual fixes.
        # Description = the commit subject (with shas appended for
        # traceability).
        for f in files:
            try:
                record_fix(
                    pr,
                    file_path=f,
                    line_start=0,
                    line_end=0,
                    description=f"{subject}",
                    source="git",
                    commit_sha=sha,
                )
                summary["fixes_recorded"] += 1
            except (ValueError, sqlite3.Error):
                # Bad row (e.g., empty file_path) — skip but keep scanning
                continue

    return summary


# v3.7.0 fix (D): the startup git fix-history scan (server.py) runs ONCE, so a
# long-lived MCP process never sees `fix:` commits that land after boot — the
# Anti-Regression hero goes stale until the next restart. This staleness-gated
# refresh re-scans ONLY when git HEAD advanced, so it is cheap to call often.
_last_scanned_head: dict[str, str] = {}
# M8: (head, monotonic-ts) of the last FAILED scan per project — bounds wasted
# git-log walks under a degraded-git condition (a HEAD move clears it).
_failed_scan_head: dict[str, tuple[str, float]] = {}
_FAILED_SCAN_BACKOFF_SEC = 300.0


def _current_head(project_root: Path) -> str | None:
    """Return the current HEAD sha, or None if not a git repo / git missing."""
    import subprocess

    try:
        result = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def refresh_fix_history_if_stale(
    project_root: Path, *, max_commits: int = 1000
) -> dict[str, Any]:
    """Re-scan git fix-history, but ONLY when HEAD moved since the last scan.

    Cheap to call repeatedly: when HEAD is unchanged it returns immediately
    with ``rescanned=False`` and does no git-log walk. When HEAD advanced it
    delegates to :func:`scan_git_log` (itself idempotent — skips SHAs already
    recorded) and updates the per-project HEAD marker.

    Returns the scan summary augmented with ``{"rescanned": bool, "head":
    <sha|None>}``. Never raises — mirrors ``scan_git_log``'s error shape.
    """
    import time

    pr = project_root.resolve()
    key = str(pr)
    head = _current_head(pr)
    if head is None:
        return {"rescanned": False, "head": None, "error": "not a git repo / no git"}
    if _last_scanned_head.get(key) == head:
        return {"rescanned": False, "head": head}
    # M8: if the LAST scan for this exact HEAD errored, back off — don't re-walk
    # git-log every call (this runs on the anti-regression read hot path). A
    # HEAD move clears the backoff immediately (different key value below).
    failed = _failed_scan_head.get(key)
    if (
        failed
        and failed[0] == head
        and (time.monotonic() - failed[1]) < _FAILED_SCAN_BACKOFF_SEC
    ):
        return {
            "rescanned": False,
            "head": head,
            "error": "recent scan failed (backoff)",
        }
    summary = scan_git_log(pr, max_commits=max_commits)
    if "error" not in summary:
        # Only advance the marker on a clean scan, so a transient failure
        # doesn't wedge the store into "scanned" for a HEAD it never read.
        _last_scanned_head[key] = head
        _failed_scan_head.pop(key, None)
    else:
        _failed_scan_head[key] = (head, time.monotonic())
    return {**summary, "rescanned": True, "head": head}


# Throttle the on-read refresh so a burst of lookup() calls (the hero checks
# every edit) does at most one `git rev-parse` per window per project.
_last_read_refresh: dict[str, float] = {}
_READ_REFRESH_THROTTLE_SEC = 30.0


def _maybe_refresh_on_read(project_root: Path) -> None:
    """Throttled, best-effort staleness refresh invoked from ``lookup``.

    No-op when CODEVIRA_NO_GIT_SCAN=1 or when called again within the throttle
    window. Never raises — a git hiccup must not break a fix-history read.
    """
    import os
    import time

    if os.environ.get("CODEVIRA_NO_GIT_SCAN") == "1":
        return
    key = str(project_root)
    now = time.monotonic()
    last = _last_read_refresh.get(key)
    if last is not None and (now - last) < _READ_REFRESH_THROTTLE_SEC:
        return
    _last_read_refresh[key] = now
    try:
        refresh_fix_history_if_stale(project_root)
    except Exception:  # noqa: BLE001 — best-effort; never break a read
        pass
