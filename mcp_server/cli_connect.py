"""``codevira connect`` — a tiny stdio MCP server that forwards to the daemon.

For clients that can only launch a stdio command (Claude Desktop). Every
JSON-RPC message read from stdin is POSTed to the shared daemon with the bearer
token and the project header; whatever comes back (plain JSON or an SSE stream)
is written to stdout, one JSON message per line.

Contract:
  * stdout carries ONLY MCP messages; diagnostics go to stderr.
  * exits 0 on stdin EOF, after in-flight requests finish;
  * a daemon that is down / refuses / times out becomes a JSON-RPC error
    reply for that request id, never a hang or a silent drop.
Stdlib only on purpose: it is spawned per conversation.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import uuid
from typing import IO, Any

REQUEST_TIMEOUT_S = 300.0
_ERR_DAEMON = -32001


def _error(msg_id: Any, text: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": _ERR_DAEMON, "message": text},
    }


def _sse_messages(lines: IO[bytes]):
    """Yield the JSON payload of each SSE event in ``lines``."""
    buf: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line == "":
            if buf:
                yield "\n".join(buf)
                buf = []
        elif line.startswith("data:"):
            buf.append(line[5:].lstrip(" "))
    if buf:
        yield "\n".join(buf)


class Forwarder:
    def __init__(self, url: str, token: str, project: str, out: IO[str]) -> None:
        self.url = url
        self.token = token
        self.project = project
        self.out = out
        # One id per connector process = per client window. Without it every
        # agent on the shared daemon would log under the daemon's one id.
        self.session_id = "connect-" + uuid.uuid4().hex[:12]
        self.ide = os.environ.get("CODEVIRA_IDE", "").strip()
        self._lock = threading.Lock()

    def emit(self, msg: dict) -> None:
        line = json.dumps(msg, separators=(",", ":"))
        with self._lock:
            self.out.write(line + "\n")
            self.out.flush()

    def forward(self, raw: str, msg: Any) -> None:
        from mcp_server.egress import LoopbackError, LoopbackHTTPError, open_loopback

        msg_id = msg.get("id") if isinstance(msg, dict) else None
        wants_reply = isinstance(msg, dict) and "id" in msg and "method" in msg
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Codevira-Project": self.project,
            "X-Codevira-Session": self.session_id,
            # The Desktop entry sets CODEVIRA_IDE=claude_desktop in this
            # bridge's env; forward it so the daemon records the right tool.
            **({"X-Codevira-IDE": self.ide} if self.ide else {}),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        got_reply = False
        try:
            with open_loopback(
                self.url,
                data=raw.encode("utf-8"),
                headers=headers,
                timeout=REQUEST_TIMEOUT_S,
            ) as resp:
                ctype = resp.headers.get("Content-Type", "")
                if "text/event-stream" in ctype:
                    for payload in _sse_messages(resp):
                        self._relay(payload)
                        got_reply = True
                else:
                    body = resp.read().decode("utf-8", "replace").strip()
                    if body:
                        self._relay(body)
                        got_reply = True
        except LoopbackHTTPError as e:
            hint = ""
            try:
                hint = json.loads(e.body).get("hint", "")
            except (ValueError, AttributeError):
                pass
            if wants_reply:
                self.emit(
                    _error(
                        msg_id,
                        f"codevira daemon refused the request (HTTP {e.status}). "
                        f"{hint}".strip(),
                    )
                )
            return
        except (LoopbackError, ValueError) as e:
            if wants_reply:
                self.emit(
                    _error(
                        msg_id,
                        f"codevira daemon is not reachable at {self.url} ({e}). "
                        "Start it with `codevira daemon run`.",
                    )
                )
            return
        if wants_reply and not got_reply:
            self.emit(_error(msg_id, "codevira daemon returned no response"))

    def _relay(self, payload: str) -> None:
        try:
            self.emit(json.loads(payload))
        except ValueError:
            print("codevira connect: dropped a non-JSON reply", file=sys.stderr)


def run(
    project: str, *, stdin: IO[str] | None = None, stdout: IO[str] | None = None
) -> int:
    from mcp_server.daemon_client import daemon_url, ensure_running, read_token

    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    up = ensure_running()
    token = read_token()  # the daemon creates it on first start
    if not up:
        print(
            "codevira connect: daemon is not running and could not be started; "
            "requests will return an error until it is.",
            file=sys.stderr,
        )
    fwd = Forwarder(daemon_url(), token or "", project, stdout)

    threads: list[threading.Thread] = []
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            fwd.emit(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }
            )
            continue
        t = threading.Thread(target=fwd.forward, args=(raw, msg), daemon=True)
        t.start()
        threads = [x for x in threads if x.is_alive()] + [t]
    for t in threads:  # stdin closed: let in-flight replies land, then exit
        t.join(timeout=REQUEST_TIMEOUT_S)
    return 0


def cmd_connect(args) -> int:
    from pathlib import Path

    project = getattr(args, "project", None)
    if not project:
        print("codevira connect: --project PATH is required", file=sys.stderr)
        return 2
    return run(str(Path(project).expanduser().resolve()))
