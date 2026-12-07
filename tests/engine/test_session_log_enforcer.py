"""
test_session_log_enforcer.py — v3.2.0 enforcement of write_session_log.

These tests are deliberately built against REAL filesystems + git repos
(no mocks) so a future schema drift in sessions.jsonl or active_sessions.jsonl
fails fast.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from mcp_server.engine.events import EventType, HookEvent
from mcp_server.engine.policies.session_log_enforcer import (
    _OUTCOMES_MAX_BYTES,
    SessionLogEnforcer,
    _active_path,
    _count_commits_since,
    _lookup_active,
    _outcomes_path,
    _session_log_written,
)


# =====================================================================
# Fixtures
# =====================================================================


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEVIRA_SESSION_LOG_ENFORCER_MODE", raising=False)


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    """A tmp project with .codevira/ + .codevira-cache/ pre-created."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".codevira").mkdir()
    (root / ".codevira-cache").mkdir()
    return root


@pytest.fixture
def git_project(project_root: Path) -> Path:
    """Project with an initialized git repo + a baseline commit."""
    subprocess.run(["git", "init", "-q"], cwd=str(project_root), check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@codevira.local"],
        cwd=str(project_root),
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=str(project_root),
        check=True,
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=str(project_root),
        check=True,
    )
    (project_root / "README.md").write_text("baseline\n")
    subprocess.run(["git", "add", "."], cwd=str(project_root), check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "baseline"],
        cwd=str(project_root),
        check=True,
    )
    return project_root


def _make_event(
    event_type: EventType,
    project_root: Path,
    *,
    session_id: str | None = "session-uuid-abc",
    timestamp: float | None = None,
) -> HookEvent:
    return HookEvent(
        event_type=event_type,
        project_root=project_root,
        session_id=session_id,
        timestamp=timestamp if timestamp is not None else time.time(),
    )


def _git_commit(project_root: Path, msg: str, *, at_epoch: float | None = None) -> None:
    """Add an empty commit so we can advance HEAD without churning files.

    ``at_epoch``: override commit timestamp via GIT_COMMITTER_DATE +
    GIT_AUTHOR_DATE. Necessary because git's --since is 1s-resolution;
    pinning explicit timestamps avoids same-second collisions on fast
    test fixtures.
    """
    import os as _os

    env = _os.environ.copy()
    if at_epoch is not None:
        date_str = f"@{int(at_epoch)} +0000"
        env["GIT_COMMITTER_DATE"] = date_str
        env["GIT_AUTHOR_DATE"] = date_str
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", msg],
        cwd=str(project_root),
        check=True,
        env=env,
    )


def _head_commit_epoch(project_root: Path) -> float:
    """Epoch seconds of HEAD's commit timestamp."""
    result = subprocess.run(
        ["git", "log", "-1", "--format=%ct"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return float(result.stdout.strip())


def _ts_after_head(project_root: Path) -> float:
    """Anchor ``started_at`` 1s after HEAD — git's --since is second-resolution."""
    return _head_commit_epoch(project_root) + 1.0


def _write_session_log_entry(project_root: Path, *, ts_epoch: float) -> None:
    """Append a sessions.jsonl entry stamped at ``ts_epoch``."""
    from datetime import datetime, timezone

    ts_iso = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()
    entry = {
        "ts": ts_iso,
        "session_id": "user-slug",
        "task": "test task",
        "phase": "test phase",
        "summary": None,
        "decision_ids": [],
        "outcome": None,
        "id": "S999999",
    }
    sessions_path = project_root / ".codevira" / "sessions.jsonl"
    with sessions_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


# =====================================================================
# SESSION_START stage
# =====================================================================


class TestSessionStart:
    def test_no_session_id_allows_no_record(self, project_root: Path) -> None:
        policy = SessionLogEnforcer()
        event = _make_event(
            EventType.SESSION_START,
            project_root,
            session_id=None,
        )
        verdict = policy.evaluate(event, None)
        assert verdict.is_allowing()
        assert not _active_path(project_root).exists()

    def test_records_marker(self, project_root: Path) -> None:
        policy = SessionLogEnforcer()
        event = _make_event(
            EventType.SESSION_START,
            project_root,
            session_id="abc-123",
            timestamp=1_000_000.0,
        )
        verdict = policy.evaluate(event, None)
        assert verdict.is_allowing()
        assert verdict.metadata.get("recorded") is True

        path = _active_path(project_root)
        assert path.exists()
        rows = [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]
        assert len(rows) == 1
        assert rows[0]["session_id"] == "abc-123"
        assert rows[0]["started_at"] == 1_000_000.0
        assert rows[0]["project_root"] == str(project_root)

    def test_creates_cache_dir_when_missing(self, tmp_path: Path) -> None:
        # No .codevira-cache/ pre-created — policy should create it.
        root = tmp_path / "fresh"
        root.mkdir()
        policy = SessionLogEnforcer()
        event = _make_event(EventType.SESSION_START, root, session_id="s1")
        verdict = policy.evaluate(event, None)
        assert verdict.is_allowing()
        assert (root / ".codevira-cache").is_dir()
        assert _active_path(root).exists()

    def test_multiple_session_starts_returns_latest(self, project_root: Path) -> None:
        policy = SessionLogEnforcer()
        for ts in (100.0, 200.0, 300.0):
            policy.evaluate(
                _make_event(
                    EventType.SESSION_START,
                    project_root,
                    session_id="dup",
                    timestamp=ts,
                ),
                None,
            )
        latest = _lookup_active(project_root, "dup")
        assert latest is not None
        assert latest["started_at"] == 300.0


# =====================================================================
# STOP stage — happy paths
# =====================================================================


class TestStopNoOp:
    def test_no_session_id_allows(self, project_root: Path) -> None:
        policy = SessionLogEnforcer()
        event = _make_event(EventType.STOP, project_root, session_id=None)
        verdict = policy.evaluate(event, None)
        assert verdict.is_allowing()

    def test_no_active_record_allows(self, project_root: Path) -> None:
        """Cached/restored session w/o SESSION_START: don't warn."""
        policy = SessionLogEnforcer()
        event = _make_event(EventType.STOP, project_root, session_id="ghost")
        verdict = policy.evaluate(event, None)
        assert verdict.is_allowing()
        assert verdict.metadata.get("reason") == "no_active_record"

    def test_non_git_project_allows(self, project_root: Path) -> None:
        """No git repo → commit count is 0 → no warn."""
        policy = SessionLogEnforcer()
        ts = time.time() - 60
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, project_root, session_id="s1", timestamp=ts
            ),
            None,
        )
        verdict = policy.evaluate(
            _make_event(EventType.STOP, project_root, session_id="s1"),
            None,
        )
        assert verdict.is_allowing()
        assert verdict.metadata.get("commit_count") == 0

    def test_git_no_commits_since_start_allows(self, git_project: Path) -> None:
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert verdict.is_allowing()
        assert verdict.metadata.get("commit_count") == 0


# =====================================================================
# STOP stage — enforcement paths
# =====================================================================


class TestStopEnforcement:
    def test_commits_without_log_blocks_by_default(self, git_project: Path) -> None:
        """v3.8.0: the DEFAULT (no env set) is block, not warn.

        Fails against _DEFAULT_MODE = "warn" — this is the test that proves
        the data-gated flip landed.
        """
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "feat: in-session work", at_epoch=ts + 10)
        _git_commit(git_project, "fix: more work", at_epoch=ts + 20)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert verdict.action == "block"
        assert "2 commits" in (verdict.message or "")
        assert "write_session_log" in (verdict.message or "")
        assert verdict.metadata["commit_count"] == 2
        assert verdict.metadata["log_present"] is False

    def test_commits_with_log_allows(self, git_project: Path) -> None:
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "feat: shipped", at_epoch=ts + 10)
        # AI called write_session_log — entry lands after session start
        _write_session_log_entry(git_project, ts_epoch=ts + 5)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert verdict.is_allowing()
        assert verdict.metadata.get("log_present") is True

    def test_worktree_log_in_shared_store_allows(
        self, git_project: Path, tmp_path: Path
    ) -> None:
        """A linked worktree's session log lands in the MAIN worktree's store
        (D00012A), so the enforcer must look there, not in the worktree's own
        ``.codevira/`` — otherwise every worktree session is blocked forever.
        """
        from mcp_server.storage.paths import sessions_path

        wt = tmp_path / "wt"
        subprocess.run(
            ["git", "worktree", "add", "-q", str(wt), "-b", "feature"],
            cwd=str(git_project),
            check=True,
        )
        policy = SessionLogEnforcer()
        ts = _ts_after_head(wt)
        policy.evaluate(
            _make_event(EventType.SESSION_START, wt, session_id="s1", timestamp=ts),
            None,
        )
        _git_commit(wt, "feat: shipped from a worktree", at_epoch=ts + 10)
        # write_session_log resolves through the shared store, i.e. main's copy
        assert (
            sessions_path(wt).resolve()
            == (git_project / ".codevira" / "sessions.jsonl").resolve()
        )
        _write_session_log_entry(git_project, ts_epoch=ts + 5)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, wt, session_id="s1"),
            None,
        )
        assert verdict.is_allowing()
        assert verdict.metadata.get("log_present") is True

    def test_stale_log_before_session_does_not_satisfy(
        self,
        git_project: Path,
    ) -> None:
        """A pre-session log doesn't count — must be in window."""
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)

        # Stale log written WAY before this session started
        _write_session_log_entry(git_project, ts_epoch=ts - 3600)

        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "feat: stuff", at_epoch=ts + 10)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        # Subject is gap DETECTION, not the mode it's reported in.
        assert not verdict.is_allowing()

    def test_single_commit_uses_singular(self, git_project: Path) -> None:
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "fix: one thing", at_epoch=ts + 10)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert not verdict.is_allowing()
        assert "1 commit " in (verdict.message or "")
        assert "1 commits" not in (verdict.message or "")


# =====================================================================
# Mode switching
# =====================================================================


class TestMode:
    def test_block_mode_blocks(
        self,
        git_project: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("CODEVIRA_SESSION_LOG_ENFORCER_MODE", "block")
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "feat: a", at_epoch=ts + 10)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert verdict.is_blocking()
        assert verdict.metadata["mode"] == "block"

    def test_off_mode_allows_even_with_gap(
        self,
        git_project: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("CODEVIRA_SESSION_LOG_ENFORCER_MODE", "off")
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "feat: untracked", at_epoch=ts + 10)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert verdict.is_allowing()

    def test_unknown_mode_falls_back_to_default(
        self,
        git_project: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A garbage env value uses _DEFAULT_MODE — block since v3.8.0."""
        monkeypatch.setenv("CODEVIRA_SESSION_LOG_ENFORCER_MODE", "nonsense")
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "feat: x", at_epoch=ts + 10)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert verdict.action == "block"

    def test_warn_mode_still_available_as_escape_hatch(
        self,
        git_project: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The pre-v3.8.0 behavior stays one env var away."""
        monkeypatch.setenv("CODEVIRA_SESSION_LOG_ENFORCER_MODE", "warn")
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, git_project, session_id="s1", timestamp=ts
            ),
            None,
        )
        _git_commit(git_project, "feat: x", at_epoch=ts + 10)

        verdict = policy.evaluate(
            _make_event(EventType.STOP, git_project, session_id="s1"),
            None,
        )
        assert verdict.action == "warn"


# =====================================================================
# Direct helper coverage
# =====================================================================


class TestHelpers:
    def test_count_commits_non_git_returns_zero(self, project_root: Path) -> None:
        assert _count_commits_since(project_root, 0.0) == 0

    def test_count_commits_baseline_only(self, git_project: Path) -> None:
        # threshold AFTER baseline → 0 commits since
        assert _count_commits_since(git_project, _ts_after_head(git_project)) == 0

    def test_count_commits_counts_after_threshold(self, git_project: Path) -> None:
        ts = _ts_after_head(git_project)
        _git_commit(git_project, "feat: post-threshold", at_epoch=ts + 10)
        assert _count_commits_since(git_project, ts) == 1

    def test_session_log_written_missing_file(self, project_root: Path) -> None:
        # remove the sessions file the fixture pre-created
        (project_root / ".codevira" / "sessions.jsonl").unlink(missing_ok=True)
        assert _session_log_written(project_root, time.time()) is False

    def test_session_log_written_in_window(self, project_root: Path) -> None:
        threshold = time.time() - 100
        _write_session_log_entry(project_root, ts_epoch=threshold + 50)
        assert _session_log_written(project_root, threshold) is True

    def test_session_log_written_only_before_threshold(
        self,
        project_root: Path,
    ) -> None:
        threshold = time.time()
        _write_session_log_entry(project_root, ts_epoch=threshold - 1000)
        assert _session_log_written(project_root, threshold) is False


# =====================================================================
# Cross-tool registration — confirms register_default_policies wires us in
# =====================================================================


class TestRegistration:
    def test_session_log_enforcer_registered_by_default(self) -> None:
        from mcp_server.engine import (
            register_default_policies,
            registered_policies,
            reset_policies,
        )

        reset_policies()
        register_default_policies()
        names = {p.name for p in registered_policies()}
        assert "session_log_enforcer" in names

    def test_register_is_idempotent(self) -> None:
        from mcp_server.engine import (
            register_default_policies,
            registered_policies,
            reset_policies,
        )

        reset_policies()
        register_default_policies()
        register_default_policies()
        names = [p.name for p in registered_policies()]
        assert names.count("session_log_enforcer") == 1


# =====================================================================
# v3.3.0 — STOP-outcome instrumentation (data source for the
# warn→block default flip)
# =====================================================================


def _read_outcomes(project_root: Path) -> list[dict]:
    path = _outcomes_path(project_root)
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class TestOutcomesInstrumentation:
    def _start_session(
        self, policy: SessionLogEnforcer, project: Path, ts: float
    ) -> None:
        policy.evaluate(
            _make_event(
                EventType.SESSION_START, project, session_id="s1", timestamp=ts
            ),
            None,
        )

    def _stop(self, policy: SessionLogEnforcer, project: Path):
        return policy.evaluate(
            _make_event(EventType.STOP, project, session_id="s1"),
            None,
        )

    def test_gap_records_gap_warned(
        self,
        git_project: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """warn-mode instrumentation still records gap_warned (v3.8.0 made
        block the default, so warn must be requested explicitly here)."""
        monkeypatch.setenv("CODEVIRA_SESSION_LOG_ENFORCER_MODE", "warn")
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        self._start_session(policy, git_project, ts)
        _git_commit(git_project, "feat: work", at_epoch=ts + 10)

        verdict = self._stop(policy, git_project)

        assert verdict.action == "warn"
        outcomes = _read_outcomes(git_project)
        assert len(outcomes) == 1
        assert outcomes[0]["outcome"] == "gap_warned"
        assert outcomes[0]["commit_count"] == 1
        assert outcomes[0]["mode"] == "warn"
        assert outcomes[0]["session_id"] == "s1"

    def test_gap_records_gap_blocked_by_default(self, git_project: Path) -> None:
        """v3.8.0: with no env set the outcome row is gap_blocked."""
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        self._start_session(policy, git_project, ts)
        _git_commit(git_project, "feat: work", at_epoch=ts + 10)

        verdict = self._stop(policy, git_project)

        assert verdict.action == "block"
        outcomes = _read_outcomes(git_project)
        assert len(outcomes) == 1
        assert outcomes[0]["outcome"] == "gap_blocked"
        assert outcomes[0]["mode"] == "block"

    def test_compliant_recorded(self, git_project: Path) -> None:
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        self._start_session(policy, git_project, ts)
        _git_commit(git_project, "feat: work", at_epoch=ts + 10)
        _write_session_log_entry(git_project, ts_epoch=ts + 5)

        verdict = self._stop(policy, git_project)

        assert verdict.is_allowing()
        outcomes = _read_outcomes(git_project)
        assert [o["outcome"] for o in outcomes] == ["compliant"]

    def test_no_commits_recorded_as_skip(self, git_project: Path) -> None:
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        self._start_session(policy, git_project, ts)

        verdict = self._stop(policy, git_project)

        assert verdict.is_allowing()
        outcomes = _read_outcomes(git_project)
        assert [o["outcome"] for o in outcomes] == ["skip_no_commits"]
        assert outcomes[0]["commit_count"] == 0

    def test_block_mode_records_gap_blocked(
        self, git_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CODEVIRA_SESSION_LOG_ENFORCER_MODE", "block")
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        self._start_session(policy, git_project, ts)
        _git_commit(git_project, "feat: work", at_epoch=ts + 10)

        verdict = self._stop(policy, git_project)

        assert verdict.action == "block"
        outcomes = _read_outcomes(git_project)
        assert [o["outcome"] for o in outcomes] == ["gap_blocked"]
        assert outcomes[0]["mode"] == "block"

    def test_rotation_at_size_cap(self, git_project: Path) -> None:
        """P5 bound: file at the cap rotates to .1 before the append."""
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        self._start_session(policy, git_project, ts)

        path = _outcomes_path(git_project)
        path.parent.mkdir(parents=True, exist_ok=True)
        filler = json.dumps({"outcome": "filler"})
        line_count = (_OUTCOMES_MAX_BYTES // len(filler)) + 1
        path.write_text((filler + "\n") * line_count, encoding="utf-8")
        assert path.stat().st_size >= _OUTCOMES_MAX_BYTES

        self._stop(policy, git_project)

        rotated = path.with_suffix(path.suffix + ".1")
        assert rotated.exists()
        assert rotated.stat().st_size >= _OUTCOMES_MAX_BYTES
        fresh = _read_outcomes(git_project)
        assert len(fresh) == 1  # only the new record

    def test_instrumentation_failure_never_changes_verdict(
        self, git_project: Path
    ) -> None:
        """Outcomes path unwritable (a directory) → verdict still correct."""
        policy = SessionLogEnforcer()
        ts = _ts_after_head(git_project)
        self._start_session(policy, git_project, ts)
        _git_commit(git_project, "feat: work", at_epoch=ts + 10)
        # open(..., "a") on a directory raises IsADirectoryError (OSError)
        _outcomes_path(git_project).mkdir(parents=True, exist_ok=True)

        verdict = self._stop(policy, git_project)

        # Subject is "instrumentation failure never changes the verdict",
        # not which mode the verdict is in.
        assert not verdict.is_allowing()
        assert "write_session_log" in (verdict.message or "")
