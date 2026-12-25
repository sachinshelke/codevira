"""The shared daemon: ONE process, many agents, many projects, no crosstalk.

What this file defends
----------------------
* Isolation over REAL HTTP: 16+ concurrent client sessions across 4 temp
  projects (one path contains a space) never read or write another project's
  memory, lose a write, or mint a duplicate decision id. A NEGATIVE CONTROL
  (a daemon whose binding is deliberately broken) is run through the very same
  check and must be caught, otherwise "no leaks" would only mean the check is
  blind.
* An unbound request is refused with ``project_not_bound`` and writes nothing,
  not even in the daemon's own working directory.
* Auth and DNS-rebinding defence: 401 without/with a wrong token, 403 for a
  bad Origin or Host, loopback-only listener, 0600 secrets.
* Background work keeps its project: every thread/Timer started while handling
  a request writes to THAT request's project. (stdio is covered by the rest of
  the suite, which must stay green.)
* Per-project watchers start lazily and stop when idle.

The daemon under test runs as a real subprocess with a throw-away
``CODEVIRA_HOME``; nothing here touches the developer's ``~/.codevira``.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest

from mcp_server import _procs
from mcp_server import paths as paths_mod
from mcp_server.paths import (
    ProjectNotBoundError,
    bound_project,
    resolve_request_project,
    with_current_project,
)

REPO = Path(__file__).resolve().parent.parent

N_PROJECTS = 4
AGENTS_PER_PROJECT = 4  # 16 concurrent sessions
WRITES_PER_AGENT = 5


# ── helpers ────────────────────────────────────────────────────────────────


def _make_project(root: Path) -> Path:
    """An opted-in project (in-repo ``.codevira/config.yaml``)."""
    (root / ".codevira").mkdir(parents=True)
    (root / ".codevira" / "config.yaml").write_text(
        "project:\n  name: " + root.name.replace(" ", "_") + "\n"
    )
    return root.resolve()


def _make_projects(base: Path) -> list[Path]:
    names = ["alpha", "beta with space", "gamma", "delta"]
    return [_make_project(base / n) for n in names]


class Daemon:
    def __init__(self, proc, home: Path, cwd: Path, info: dict, token: str) -> None:
        self.proc = proc
        self.home = home
        self.cwd = cwd
        self.port = info["port"]
        self.info = info
        self.token = token
        self.output: list[str] = []  # filled by a reader thread

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def headers(self, project: Path | None = None, **extra: str) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.token}"}
        if project is not None:
            h["X-Codevira-Project"] = str(project)
        h.update(extra)
        return h


def _assert_mode(path, mode):
    """Windows has no POSIX mode bits to check; there the ACL of the user's
    profile folder is what keeps these files private."""
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == mode, path.name


def _start_daemon(
    tmp: Path, launcher_body: str | None = None, env_extra: dict | None = None
) -> Daemon:
    home = tmp / "home"
    cwd = tmp / "daemon-cwd"
    home.mkdir()
    cwd.mkdir()
    env = dict(os.environ)
    env.update(
        CODEVIRA_HOME=str(home),
        CODEVIRA_NO_UPDATE_CHECK="1",
        PYTHONPATH=str(REPO) + os.pathsep + env.get("PYTHONPATH", ""),
    )
    env.pop("CODEVIRA_PROJECT_DIR", None)
    env.update(env_extra or {})
    # Not sys.executable: in a Windows venv that is a launcher, and the pid in
    # daemon.json would not be proc.pid.
    python = _procs.python_executable(env)
    if launcher_body is None:
        cmd = [python, "-m", "mcp_server", "daemon", "run", "--port", "0"]
    else:
        script = tmp / "launcher.py"
        script.write_text(launcher_body, encoding="utf-8")
        cmd = [python, str(script)]
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    info_file = home / "daemon" / "daemon.json"
    deadline = time.time() + 60
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"daemon exited early:\n{proc.stdout.read()}")
        if info_file.is_file():
            try:
                info = json.loads(info_file.read_text())
                break
            except ValueError:
                pass
        time.sleep(0.05)
    else:
        proc.kill()
        raise RuntimeError("daemon never wrote daemon.json")
    token = (home / "daemon" / "token").read_text().strip()
    d = Daemon(proc, home, cwd, info, token)
    # Keep reading the daemon's output. A pipe nobody reads fills (a few KB
    # on Windows) and the daemon then blocks on its next print, so a test
    # sees a hang that has nothing to do with the code under test.
    threading.Thread(
        target=lambda: d.output.extend(iter(proc.stdout.readline, "")),
        daemon=True,
        name="test-daemon-output",
    ).start()
    # Wait until it actually answers.
    for _ in range(200):
        try:
            if httpx.get(d.url + "/health", timeout=2).status_code == 200:
                return d
        except httpx.HTTPError:
            time.sleep(0.05)
    proc.kill()
    raise RuntimeError("daemon never became healthy")


def _stop_daemon(d: Daemon) -> None:
    d.proc.terminate()
    try:
        d.proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        d.proc.kill()
        d.proc.wait()


@pytest.fixture(scope="module")
def daemon(tmp_path_factory):
    d = _start_daemon(tmp_path_factory.mktemp("daemon"))
    yield d
    _stop_daemon(d)


# MCP client over real HTTP -------------------------------------------------


async def _session_calls(
    d: Daemon, project: Path | None, calls: list[tuple[str, dict]]
):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    out = []
    async with streamablehttp_client(d.url + "/mcp", headers=d.headers(project)) as (
        r,
        w,
        _,
    ):
        async with ClientSession(r, w) as s:
            await s.initialize()
            for name, args in calls:
                res = await s.call_tool(name, args)
                out.append(json.loads(res.content[0].text))
    return out


def _call(d: Daemon, project: Path | None, name: str, args: dict | None = None):
    return asyncio.run(_session_calls(d, project, [(name, args or {})]))[0]


def _decision_args(marker: str) -> dict:
    # Distinct tokens so the dedupe/supersede heuristics never merge two writes.
    words = " ".join(uuid.uuid4().hex for _ in range(3))
    return {
        "title": f"t {marker}",
        "decision": f"{marker} {words}",
        "rationale": f"because {uuid.uuid4().hex}",
        "tags": ["daemon-test"],
    }


async def _agent(d: Daemon, p_idx: int, project: Path, a_idx: int, markers: list):
    calls = []
    mine = []
    for i in range(WRITES_PER_AGENT):
        m = f"mk{p_idx}x{a_idx}x{i}x{uuid.uuid4().hex[:8]}"
        mine.append(m)
        calls.append(("record_decision", _decision_args(m)))
        calls.append(("list_decisions", {"limit": 5}))
    results = await _session_calls(d, project, calls)
    ok = [r for r in results[0::2]]
    markers.append((p_idx, mine, ok))


def _run_workload(d: Daemon, projects: list[Path]):
    async def go():
        markers: list = []
        await asyncio.gather(
            *(
                _agent(d, p, projects[p], a, markers)
                for p in range(len(projects))
                for a in range(AGENTS_PER_PROJECT)
            )
        )
        return markers

    return asyncio.run(go())


def _check_isolation(
    projects: list[Path], markers: list, scan_roots: list[Path]
) -> list[str]:
    """Return every isolation violation found. Empty list = clean.

    * a marker present in a file outside its own project  -> cross-project leak
    * fewer decisions on disk than writes acknowledged      -> lost write
    * a repeated decision id within one project             -> duplicate id
    """
    violations: list[str] = []
    expected: dict[int, set[str]] = {i: set() for i in range(len(projects))}
    for p_idx, mine, _ok in markers:
        expected[p_idx].update(mine)

    files = [f for root in scan_roots for f in root.rglob("*") if f.is_file()]
    texts: dict[Path, str] = {}
    for f in files:
        if f.suffix in (".jsonl", ".json", ".yaml", ".log", ".md", ".txt", ""):
            try:
                texts[f] = f.read_text(errors="replace")
            except OSError:
                pass

    for p_idx, ms in expected.items():
        own = projects[p_idx]
        for m in ms:
            for f, t in texts.items():
                if m in t and own not in f.parents:
                    violations.append(f"LEAK: {m} (project {p_idx}) found in {f}")

    for p_idx, proj in enumerate(projects):
        dec_file = proj / ".codevira" / "decisions.jsonl"
        ids: list[str] = []
        body = dec_file.read_text() if dec_file.is_file() else ""
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("id"):
                ids.append(rec["id"])
        on_disk = {m for m in expected[p_idx] if m in body}
        if on_disk != expected[p_idx]:
            violations.append(
                f"LOST: project {p_idx} wrote {len(expected[p_idx])} decisions, "
                f"{len(on_disk)} on disk"
            )
        if len(ids) != len(set(ids)):
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            violations.append(f"DUPLICATE ids in project {p_idx}: {dupes[:5]}")
    return violations


# ── isolation over real HTTP ───────────────────────────────────────────────


class TestIsolationOverHttp:
    def test_16_agents_4_projects_no_crosstalk(self, daemon, tmp_path):
        projects = _make_projects(tmp_path)
        assert any(" " in str(p) for p in projects), "one path must contain a space"

        markers = _run_workload(daemon, projects)

        assert len(markers) == N_PROJECTS * AGENTS_PER_PROJECT  # 16 sessions
        # Every write was acknowledged as recorded.
        for _p, _mine, ok in markers:
            assert all(r.get("recorded") is True for r in ok), ok
        # The check has something real to chew on.
        assert (projects[0] / ".codevira" / "decisions.jsonl").is_file()

        violations = _check_isolation(projects, markers, [tmp_path, daemon.home])
        assert violations == []

    def test_each_project_reads_only_its_own_memory(self, daemon, tmp_path):
        projects = _make_projects(tmp_path)
        for i, p in enumerate(projects):
            res = _call(daemon, p, "record_decision", _decision_args(f"only{i}x"))
            assert res["recorded"] is True
        for i, p in enumerate(projects):
            listed = _call(daemon, p, "list_decisions", {"limit": 50})
            text = json.dumps(listed)
            assert f"only{i}x" in text
            for j in range(len(projects)):
                if j != i:
                    assert f"only{j}x" not in text

    def test_negative_control_the_check_detects_broken_binding(self, tmp_path):
        """Same workload, same check, but the daemon binds EVERY request to the
        first project. The check must scream; otherwise it proves nothing."""
        launcher = textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(REPO)!r})
            import mcp_server.paths as p
            _orig = p.resolve_request_project
            _first = []
            def broken(raw):
                root, problem = _orig(raw)
                if root is None:
                    return root, problem
                if not _first:
                    _first.append(root)
                return _first[0], None   # <- the deliberate defect
            p.resolve_request_project = broken
            from mcp_server.daemon import run_daemon
            sys.exit(run_daemon(port=0))
            """
        )
        (tmp_path / "bd").mkdir()
        (tmp_path / "projs").mkdir()
        d = _start_daemon(tmp_path / "bd", launcher)
        try:
            projects = _make_projects(tmp_path / "projs")
            markers = _run_workload(d, projects)
            violations = _check_isolation(projects, markers, [tmp_path / "projs"])
        finally:
            _stop_daemon(d)
        assert any(v.startswith("LEAK") for v in violations), violations
        assert any(v.startswith("LOST") for v in violations), violations


# ── unbound requests ───────────────────────────────────────────────────────


def _tree_snapshot(*roots: Path) -> dict[str, int]:
    snap = {}
    for r in roots:
        for f in r.rglob("*"):
            if f.is_file():
                snap[str(f)] = f.stat().st_size
    return snap


class TestUnboundRequests:
    def test_write_and_read_refuse_and_write_nothing(self, daemon, tmp_path):
        projects = _make_projects(tmp_path)
        before = _tree_snapshot(tmp_path, daemon.cwd)
        wrote = _call(daemon, None, "record_decision", _decision_args("unbound"))
        read = _call(daemon, None, "list_decisions", {})
        for res in (wrote, read):
            assert res["error"] == "project_not_bound"
            assert res["recorded"] is False
            assert "X-Codevira-Project" in res["hint"]
        # Nothing appeared in any project, in the daemon's cwd, or in a fresh
        # .codevira anywhere the daemon might have fallen back to.
        assert _tree_snapshot(tmp_path, daemon.cwd) == before
        assert not (daemon.cwd / ".codevira").exists()
        assert not any((p / ".codevira" / "decisions.jsonl").exists() for p in projects)

    def test_relative_project_is_unbound_with_a_reason(self, daemon):
        res = _call(
            daemon, Path("relative/path"), "record_decision", _decision_args("r")
        )
        assert res["error"] == "project_not_bound"
        assert "not an absolute path" in res["hint"]

    def test_query_param_binds_when_no_header(self, daemon, tmp_path):
        proj = _make_project(tmp_path / "viaquery dir")

        # Drive it with raw httpx: initialize is not needed in stateless mode.
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "record_decision",
                "arguments": _decision_args("viaquery"),
            },
        }
        r = httpx.post(
            f"{daemon.url}/mcp",
            params={"project": str(proj)},
            headers={
                **daemon.headers(),
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=30,
        )
        assert r.status_code == 200, r.text
        assert "viaquery" in (proj / ".codevira" / "decisions.jsonl").read_text()
        assert not (daemon.cwd / ".codevira").exists()

    def test_header_wins_over_query(self):
        scope = {
            "headers": [(b"x-codevira-project", b"/from/header")],
            "query_string": b"project=/from/query",
        }
        from mcp_server.daemon import requested_project

        assert requested_project(scope) == "/from/header"
        scope["headers"] = []
        assert requested_project(scope) == "/from/query"

    def test_vanished_folder_keeps_the_existing_gate_message(self, daemon, tmp_path):
        gone = tmp_path / "gone"
        res = _call(daemon, gone, "record_decision", _decision_args("g"))
        assert res["error"] == "project_folder_missing"
        assert res["recorded"] is False
        assert not gone.exists()


class TestUnboundInProcess:
    """The second line of defence: even if a call got past the dispatcher's
    gate, nothing in the storage layer may guess a project."""

    def test_resolution_refuses_instead_of_falling_back_to_cwd(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(paths_mod, "_daemon_mode", True)
        monkeypatch.setattr(paths_mod, "_project_dir_override", tmp_path)
        monkeypatch.setenv("CODEVIRA_PROJECT_DIR", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        with pytest.raises(ProjectNotBoundError):
            paths_mod.get_project_root()
        with pytest.raises(ProjectNotBoundError):
            paths_mod.get_data_dir()
        assert issubclass(
            ProjectNotBoundError, ValueError
        )  # background work degrades quietly


class TestSlowCallsDoNotStallOthers:
    def test_one_slow_tool_leaves_the_server_responsive(self, tmp_path):
        """get_roadmap is made to take 3s inside the daemon. While it runs,
        /health and another agent's call on another project must answer fast.
        With the handler run inline on the event loop they would wait ~3s."""
        launcher = textwrap.dedent(
            f"""
            import sys, time
            sys.path.insert(0, {str(REPO)!r})
            import mcp_server.server as srv
            def slow():
                time.sleep(3)
                return {{"slow": True}}
            srv.get_roadmap = slow
            from mcp_server.daemon import run_daemon
            sys.exit(run_daemon(port=0))
            """
        )
        (tmp_path / "sd").mkdir()
        d = _start_daemon(tmp_path / "sd", launcher)
        try:
            a, b = _make_project(tmp_path / "a"), _make_project(tmp_path / "b")
            _call(d, b, "list_decisions", {})  # warm b's lazy startup
            out: dict = {}

            def slow_call():
                t0 = time.perf_counter()
                out["slow"] = _call(d, a, "get_roadmap", {})
                out["slow_s"] = time.perf_counter() - t0

            th = threading.Thread(target=slow_call)
            th.start()
            time.sleep(1.0)  # the slow call is now in flight
            t0 = time.perf_counter()
            assert httpx.get(d.url + "/health", timeout=10).status_code == 200
            health_s = time.perf_counter() - t0
            t0 = time.perf_counter()
            fast = _call(d, b, "list_decisions", {})
            fast_s = time.perf_counter() - t0
            th.join(30)
        finally:
            _stop_daemon(d)
        assert out["slow_s"] >= 3.0 and out["slow"].get("slow") is True
        assert "error" not in fast
        assert health_s < 1.0, health_s
        assert fast_s < 1.5, fast_s


class TestResolveRequestProject:
    def test_empty_is_none(self):
        assert resolve_request_project(None) == (None, None)
        assert resolve_request_project("  ") == (None, None)

    def test_relative_is_refused_with_reason(self):
        root, problem = resolve_request_project("a/b")
        assert root is None and "absolute" in problem

    def test_subfolder_resolves_to_project_root(self, tmp_path):
        proj = _make_project(tmp_path / "p")
        sub = proj / "src" / "deep"
        sub.mkdir(parents=True)
        assert resolve_request_project(str(sub)) == (proj, None)

    def test_missing_folder_is_not_walked_up_to_a_parent_project(self, tmp_path):
        proj = _make_project(tmp_path / "p")
        ghost = proj / "was-here"
        root, problem = resolve_request_project(str(ghost))
        assert problem is None
        assert root == ghost.resolve()  # NOT proj: that would adopt the parent


# ── auth + DNS-rebinding defence ───────────────────────────────────────────


def _mcp_post(d: Daemon, headers: dict, base: str | None = None):
    return httpx.post(
        (base or d.url) + "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **headers,
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        timeout=15,
    )


class TestAuth:
    def test_no_token_is_401(self, daemon):
        r = _mcp_post(daemon, {})
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == "Bearer"

    def test_wrong_token_is_401(self, daemon):
        assert _mcp_post(daemon, {"Authorization": "Bearer nope"}).status_code == 401
        assert _mcp_post(daemon, {"Authorization": "Basic abc"}).status_code == 401
        same_len = "x" * len(daemon.token)
        assert (
            _mcp_post(daemon, {"Authorization": f"Bearer {same_len}"}).status_code
            == 401
        )

    def test_right_token_passes(self, daemon, tmp_path):
        r = _mcp_post(daemon, daemon.headers(_make_project(tmp_path / "ok")))
        assert r.status_code == 200

    @pytest.mark.parametrize(
        "origin",
        [
            "http://evil.com",
            "https://127.0.0.1.evil.com",
            "null",
            "http://localhost.evil.com",
        ],
    )
    def test_foreign_origin_is_403(self, daemon, origin):
        r = _mcp_post(daemon, daemon.headers(Origin=origin))
        assert r.status_code == 403

    def test_localhost_origin_is_allowed(self, daemon, tmp_path):
        proj = _make_project(tmp_path / "o")
        r = _mcp_post(daemon, daemon.headers(proj, Origin="http://localhost:3000"))
        assert r.status_code == 200

    @pytest.mark.parametrize(
        "host",
        ["evil.com", "evil.com:%d", "127.0.0.1", "localhost:1", "192.168.1.5:%d"],
    )
    def test_bad_host_is_403_even_with_a_valid_token(self, daemon, host):
        host = host % daemon.port if "%d" in host else host
        r = _mcp_post(daemon, daemon.headers(Host=host))
        assert r.status_code == 403

    def test_bad_host_is_403_before_auth_is_even_considered(self, daemon):
        assert _mcp_post(daemon, {"Host": "evil.com"}).status_code == 403

    def test_localhost_host_name_is_allowed(self, daemon, tmp_path):
        proj = _make_project(tmp_path / "h")
        r = _mcp_post(
            daemon, daemon.headers(proj), base=f"http://localhost:{daemon.port}"
        )
        assert r.status_code == 200

    def test_health_needs_no_token_but_still_checks_host(self, daemon):
        r = httpx.get(daemon.url + "/health", timeout=5)
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["pid"] == daemon.proc.pid
        assert {"version", "uptime_s", "bound_projects"} <= set(body)
        assert daemon.token not in r.text
        assert (
            httpx.get(daemon.url + "/health", headers={"Host": "evil.com"}).status_code
            == 403
        )
        assert (
            httpx.get(
                daemon.url + "/health", headers={"Origin": "http://evil.com"}
            ).status_code
            == 403
        )

    def test_bound_project_count_grows(self, daemon, tmp_path):
        before = httpx.get(daemon.url + "/health").json()["bound_projects"]
        _call(daemon, _make_project(tmp_path / "counted"), "list_decisions", {})
        after = httpx.get(daemon.url + "/health").json()["bound_projects"]
        assert after == before + 1


class TestListenerAndFiles:
    def test_listens_on_loopback_only(self, daemon):
        assert daemon.info["host"] == "127.0.0.1"
        # Reachable on loopback ...
        socket.create_connection(("127.0.0.1", daemon.port), timeout=3).close()
        # ... and NOT on this machine's LAN address (when it has one).
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            lan = s.getsockname()[0]
        except OSError:
            lan = "127.0.0.1"
        finally:
            s.close()
        if lan.startswith("127."):
            pytest.skip("no non-loopback interface to probe")
        with pytest.raises(OSError):
            socket.create_connection((lan, daemon.port), timeout=3).close()

    def test_bind_helper_never_binds_anything_but_loopback(self):
        from mcp_server.daemon import bind_loopback

        sock = bind_loopback(0)
        try:
            assert sock.getsockname()[0] == "127.0.0.1"
        finally:
            sock.close()

    def test_secret_files_are_private(self, daemon):
        d = daemon.home / "daemon"
        for name in ("token", "daemon.json"):
            _assert_mode(d / name, 0o600)
        _assert_mode(d, 0o700)
        info = json.loads((d / "daemon.json").read_text())
        assert {"pid", "port", "version", "started_at"} <= set(info)
        assert "token" not in json.dumps(info)
        assert len(daemon.token) >= 40

    def test_token_is_stable_across_reads(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CODEVIRA_HOME", str(tmp_path))
        from mcp_server import daemon as dm

        a = dm.get_or_create_token()
        assert dm.get_or_create_token() == a

    def test_second_daemon_on_a_busy_port_refuses_cleanly(self, daemon, tmp_path):
        env = dict(
            os.environ, CODEVIRA_HOME=str(tmp_path), CODEVIRA_NO_UPDATE_CHECK="1"
        )
        r = subprocess.run(
            [
                sys.executable,
                "-m",
                "mcp_server",
                "daemon",
                "run",
                "--port",
                str(daemon.port),
            ],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert r.returncode == 1
        assert "cannot listen" in r.stderr


# ── background work keeps its project ──────────────────────────────────────


@pytest.fixture
def daemon_mode(monkeypatch):
    """Put THIS process in daemon mode for the test, then restore it."""
    monkeypatch.setattr(paths_mod, "_daemon_mode", True)
    monkeypatch.delenv("CODEVIRA_PROJECT_DIR", raising=False)
    monkeypatch.setattr(paths_mod, "_project_dir_override", None)
    yield
    paths_mod.reset_pinned_root()


def _root_seen_by(fn_holder: list):
    def rec(*_a, **_k):
        try:
            fn_holder.append(paths_mod.get_project_root())
        except ProjectNotBoundError as exc:
            fn_holder.append(exc)

    return rec


class TestBackgroundWorkKeepsItsProject:
    def test_a_bare_thread_has_no_project_and_the_wrapper_fixes_it(
        self, daemon_mode, tmp_path
    ):
        a, b = _make_project(tmp_path / "a"), _make_project(tmp_path / "b")
        seen: dict[str, object] = {}

        def probe(key):
            try:
                seen[key] = paths_mod.get_project_root()
            except ProjectNotBoundError as exc:
                seen[key] = exc

        with bound_project(a):
            bare = threading.Thread(target=probe, args=("bare",))
            wrapped = threading.Thread(
                target=with_current_project(probe), args=("wrapped",)
            )
            bare.start(), wrapped.start()
            bare.join(), wrapped.join()
        with bound_project(b):
            other = threading.Thread(
                target=with_current_project(probe), args=("other",)
            )
            other.start(), other.join()
        assert isinstance(seen["bare"], ProjectNotBoundError)  # why the wrapper exists
        assert seen["wrapped"] == a
        assert seen["other"] == b

    def test_auto_init_thread_and_per_project_state(
        self, daemon_mode, tmp_path, monkeypatch
    ):
        from mcp_server import auto_init

        a, b = _make_project(tmp_path / "a"), _make_project(tmp_path / "b")
        roots: list = []
        done = threading.Event()

        def fake_init(root, data_dir, progress=None):
            roots.append((root, paths_mod.get_project_root()))
            if progress is not None:
                progress["status"] = "ready"
            if len(roots) == 2:
                done.set()

        monkeypatch.setattr(auto_init, "_run_background_init", fake_init)
        monkeypatch.setattr(auto_init, "_daemon_inits", {})
        with bound_project(a):
            assert auto_init.ensure_project_initialized().indexing is False
        with bound_project(b):
            auto_init.ensure_project_initialized()
        assert done.wait(10)
        # Each init thread saw ITS project, and B was not skipped because A had
        # already started (the stdio global would have swallowed it).
        assert sorted(map(str, roots)) == sorted(map(str, [(a, a), (b, b)]))

    def test_post_edit_refresh_thread(self, daemon_mode, tmp_path, monkeypatch):
        from mcp_server.engine.events import EventType, HookEvent
        from mcp_server.engine.policies import post_edit_refresh as per

        a = _make_project(tmp_path / "a")
        seen: list = []
        done = threading.Event()

        def fake_refresh(file_path):
            seen.append(paths_mod.get_project_root())
            done.set()

        monkeypatch.setattr(per, "_background_refresh", fake_refresh)
        ev = HookEvent(
            event_type=EventType.POST_TOOL_USE,
            project_root=a,
            tool_name="Edit",
            tool_input={"file_path": str(a / "x.py")},
        )
        with bound_project(a):
            per.PostEditGraphRefresh().evaluate(ev)
        assert done.wait(10)
        assert seen == [a]

    def test_watcher_timer_runs_in_its_own_project_and_circuits_are_separate(
        self, daemon_mode, tmp_path, monkeypatch
    ):
        import indexer.index_codebase as ic

        a, b = _make_project(tmp_path / "a"), _make_project(tmp_path / "b")
        monkeypatch.setattr(ic, "DEBOUNCE_SECONDS", 0.01)
        ic.reset_watcher_circuit()
        seen: list = []
        fired = threading.Event()

        def fake_reindex(self):
            seen.append(paths_mod.get_project_root())
            fired.set()
            return None

        monkeypatch.setattr(ic.ReindexCoalescer, "_reindex", fake_reindex)
        with bound_project(a):
            co = ic.ReindexCoalescer(quiet=True)
        # Like a watchdog emitter thread: no context of its own.
        t = threading.Thread(target=co.request)
        t.start(), t.join()
        assert fired.wait(10)
        assert seen == [a]

        # One project's failures must not open another's circuit.
        with bound_project(a):
            for _ in range(5):
                ic._watcher_circuit_record_failure(RuntimeError("x"))
            assert ic._watcher_circuit_should_run() is False
        with bound_project(b):
            assert ic._watcher_circuit_should_run() is True
        ic.reset_watcher_circuit()

    def test_background_full_index_thread(self, daemon_mode, tmp_path, monkeypatch):
        import indexer.index_codebase as ic

        a = _make_project(tmp_path / "a")
        seen: list = []
        monkeypatch.setattr(
            ic,
            "cmd_full_rebuild",
            lambda **_k: seen.append(paths_mod.get_project_root()),
        )
        with bound_project(a):
            t = ic.start_background_full_index()
        t.join(10)
        assert seen == [a]

    def test_startup_tasks_run_once_per_project_with_the_right_project(
        self, daemon_mode, tmp_path, monkeypatch
    ):
        import mcp_server.server as srv
        from mcp_server.daemon import ProjectRegistry

        a, b = _make_project(tmp_path / "a"), _make_project(tmp_path / "b")
        seen: list = []
        both = threading.Event()

        def fake_scan():
            seen.append(paths_mod.get_project_root())
            if len(seen) >= 2:
                both.set()

        monkeypatch.setattr(srv, "run_startup_git_fix_scan", fake_scan)
        monkeypatch.setenv("CODEVIRA_NO_WATCHER", "1")
        monkeypatch.delenv("CODEVIRA_NO_GIT_SCAN", raising=False)
        reg = ProjectRegistry(idle_s=60)
        for _ in range(3):  # three requests ...
            reg.ensure_sync(a)
        reg.ensure_sync(b)
        assert both.wait(10)
        time.sleep(0.2)  # a stray second run for `a` would land by now
        assert sorted(map(str, seen)) == sorted(map(str, [a, b]))  # ... one run each
        assert reg.startup_ran(a) and reg.startup_ran(b)

    def test_memory_fanout_lands_in_the_originating_project(
        self, daemon_mode, tmp_path
    ):
        """A flush triggered under project B must not write A's observations to B."""
        from mcp_server.engine import memory_fanout
        from mcp_server.engine.events import EventType, HookEvent
        from mcp_server.storage import working_store

        a, b = _make_project(tmp_path / "a"), _make_project(tmp_path / "b")
        memory_fanout.reset_buffer()

        def event(project, tag):
            return HookEvent(
                event_type=EventType.POST_TOOL_USE,
                project_root=project,
                tool_name="Bash",
                tool_input={"command": f"make {tag}-build"},
                tool_output={"exit_code": 0},
            )

        with bound_project(a):
            memory_fanout.dispatch(event(a, "alphaonly"))
        with bound_project(b):
            memory_fanout.dispatch(event(b, "betaonly"))
            memory_fanout.flush()  # drained while B is the current project

        def contents(project):
            with bound_project(project):
                return json.dumps(working_store.list_top_k(top_k=50), default=str)

        assert "alphaonly" in contents(a) and "betaonly" not in contents(a)
        assert "betaonly" in contents(b) and "alphaonly" not in contents(b)


# ── per-project watchers: lazy start, idle stop ────────────────────────────


class TestWatcherLifecycle:
    def _project_with_src(self, root: Path) -> Path:
        _make_project(root)
        (root / "src").mkdir()
        (root / "src" / "m.py").write_text("x = 1\n")
        return root.resolve()

    def test_starts_lazily_and_stops_when_idle(
        self, daemon_mode, tmp_path, monkeypatch
    ):
        from mcp_server.daemon import ProjectRegistry

        monkeypatch.delenv("CODEVIRA_NO_WATCHER", raising=False)
        monkeypatch.setenv("CODEVIRA_NO_GIT_SCAN", "1")
        a, b = (self._project_with_src(tmp_path / n) for n in ("a", "b"))
        reg = ProjectRegistry(idle_s=900)

        assert not reg.watcher_running(a)  # nothing before a request
        asyncio.run(reg.begin(a))
        assert reg.watcher_running(a)  # started by the first request
        assert not reg.watcher_running(b)  # b has had no request: no watcher

        # In flight: never reaped, however long it has been.
        assert reg.reap_idle(now=time.monotonic() + 10_000) == []
        assert reg.watcher_running(a)

        reg.release(a)
        assert reg.reap_idle(now=time.monotonic() + 10) == []  # not idle long enough
        assert reg.watcher_running(a)
        assert reg.reap_idle(now=time.monotonic() + 901) == [a]  # idle: stopped
        assert not reg.watcher_running(a)

        asyncio.run(reg.begin(a))  # next request brings it back
        assert reg.watcher_running(a)
        reg.release(a)
        reg.stop_all()
        assert not reg.watcher_running(a)

    def test_idle_seconds_come_from_the_environment(self, monkeypatch):
        from mcp_server.daemon import DEFAULT_WATCHER_IDLE_S, ProjectRegistry

        assert DEFAULT_WATCHER_IDLE_S == 900
        monkeypatch.setenv("CODEVIRA_DAEMON_WATCHER_IDLE_S", "7")
        assert ProjectRegistry().idle_s == 7
        monkeypatch.setenv("CODEVIRA_DAEMON_WATCHER_IDLE_S", "junk")
        assert ProjectRegistry().idle_s == 900

    def test_no_watcher_for_a_project_that_never_opted_in(
        self, daemon_mode, tmp_path, monkeypatch
    ):
        from mcp_server.daemon import ProjectRegistry

        monkeypatch.delenv("CODEVIRA_AUTO_ADOPT", raising=False)
        monkeypatch.delenv("CODEVIRA_NO_WATCHER", raising=False)
        monkeypatch.setenv("CODEVIRA_NO_GIT_SCAN", "1")
        plain = tmp_path / "plain"
        (plain / "src").mkdir(parents=True)
        reg = ProjectRegistry()
        asyncio.run(reg.begin(plain.resolve()))
        assert not reg.watcher_running(plain.resolve())
        reg.release(plain.resolve())


# ── the entry point stays extensible ───────────────────────────────────────


class TestCli:
    def test_daemon_run_is_a_subcommand_with_a_default_port(self):
        r = subprocess.run(
            [sys.executable, "-m", "mcp_server", "daemon", "run", "--help"],
            cwd=REPO,
            env=dict(os.environ, CODEVIRA_NO_UPDATE_CHECK="1"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert r.returncode == 0
        assert "--port" in r.stdout and "7117" in r.stdout

    def test_bare_daemon_command_explains_itself(self):
        r = subprocess.run(
            [sys.executable, "-m", "mcp_server", "daemon"],
            cwd=REPO,
            env=dict(os.environ, CODEVIRA_NO_UPDATE_CHECK="1"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert r.returncode == 2
        assert "daemon run" in r.stderr
