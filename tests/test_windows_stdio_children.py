"""Programs the MCP server starts must not share its input pipe.

On Windows, while one read is pending on a pipe, another process holding the
same handle blocks as it starts up. The server is nearly always waiting for the
next request, so a ``git`` started then never returned.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="pipe handles only block like this on Windows"
)

REPO = Path(__file__).resolve().parent.parent

# Wait on the input pipe the way the server does, then start a program that
# does not say what its own input is.
_PROBE = """
def probe_git():
    child = subprocess.Popen(["git", "--version"], stdout=subprocess.PIPE)
    try:
        child.communicate(timeout=10)
        print("git finished", flush=True)
    except subprocess.TimeoutExpired:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(child.pid)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
        print("git blocked", flush=True)

def wait_on_input(received):
    threading.Thread(
        target=lambda: received.append(sys.stdin.buffer.readline()), daemon=True
    ).start()
    time.sleep(0.5)
"""


def _run(script: str, cwd: Path, args: tuple[str, ...] = ()) -> str:
    code = (
        "import os, subprocess, sys, threading, time\n"
        + _PROBE
        + textwrap.dedent(script)
    )
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    child = subprocess.Popen(
        [sys.executable, "-c", code, *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # The pipe stays open and silent while the probe runs.
    first = child.stdout.readline().decode()
    try:
        out, err = child.communicate(b"next request\n", timeout=60)
    except subprocess.TimeoutExpired:
        child.kill()
        out, err = child.communicate()
    return first + out.decode() + err.decode(errors="replace")


def test_a_child_starts_while_input_is_awaited_and_input_still_arrives(tmp_path):
    out = _run(
        """
        from mcp_server._console import keep_stdin_from_children
        keep_stdin_from_children()
        received = []
        wait_on_input(received)
        probe_git()
        for _ in range(100):
            if received:
                break
            time.sleep(0.1)
        print("received", received, flush=True)
        os._exit(0)
        """,
        tmp_path,
    )
    assert "git finished" in out, out
    assert "next request" in out, out


def test_the_stdio_server_protects_its_input(tmp_path):
    out = _run(
        """
        import contextlib
        import mcp.server.stdio

        @contextlib.asynccontextmanager
        async def probe_instead_of_serving():
            wait_on_input([])
            probe_git()
            os._exit(0)
            yield

        mcp.server.stdio.stdio_server = probe_instead_of_serving
        from mcp_server.server import main
        main()
        """,
        tmp_path,
    )
    assert "git finished" in out, out
