"""``codevira daemon`` subcommands.

    run           foreground (what launchd / `start` execute)
    start / stop / restart / status   background lifecycle
    install / uninstall               macOS launchd agent (KeepAlive)
    token / rotate-token              the bearer token clients send

Add a new action as a branch below plus a sub-parser in ``cli.py``.
Exit codes: 0 ok, 1 failed (message on stderr), 2 usage / unsupported
platform, 3 ``status`` when the daemon is not running.
"""

from __future__ import annotations

import json
import sys
from typing import Any


def _fmt_uptime(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)):
        return "unknown"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    return f"{s // 3600}h {(s % 3600) // 60}m"


def _print_status(st: dict[str, Any]) -> None:
    if st["running"]:
        print("codevira daemon: running")
        print(f"  pid {st['pid']}   port {st['port']}   version {st['version']}")
        print(
            f"  uptime {_fmt_uptime(st.get('uptime_s'))}   bound projects: "
            f"{st.get('bound_projects')}"
        )
        if st.get("version_mismatch"):
            print(
                f"  NOTE: installed version is {st['installed_version']}; "
                "run `codevira daemon restart` to pick it up."
            )
    elif st.get("state") == "unresponsive":
        print(
            f"codevira daemon: process {st['pid']} is alive but not answering "
            f"on port {st['port']} (starting up, or hung: `codevira daemon restart`)"
        )
    else:
        print("codevira daemon: stopped")
    kind = st.get("agent_kind", "launchd agent")
    if not st["agent_supported"]:
        print("  launchd agent: n/a (macOS only)")
    elif st["agent_installed"]:
        print(
            f"  {kind}: installed ({'loaded' if st['agent_loaded'] else 'not loaded'})"
        )
    else:
        print(f"  {kind}: not installed (`codevira daemon install`)")
    print(f"  log: {st['log']}")


def _print_started(info: dict[str, Any]) -> None:
    verb = {
        "already_running": "already running",
        "started": "started",
        "started_via_launchd": "started (launchd)",
        "restarted": "restarted",
    }.get(info.get("action", ""), "running")
    print(
        f"codevira daemon {verb}: pid {info['pid']}, "
        f"http://127.0.0.1:{info['port']}/mcp, version {info['version']}"
    )


def cmd_daemon(args) -> int:
    action = getattr(args, "daemon_action", None)
    if action == "run":
        from mcp_server.daemon import run_daemon

        return run_daemon(port=args.port)
    if action == "supervise":
        from mcp_server.daemon_supervisor import supervise

        return supervise(args.port, delay=args.delay)

    if action is None:
        print(
            "codevira daemon: missing subcommand. Try `codevira daemon run` (foreground), `codevira daemon start` "
            "or `codevira daemon status`.",
            file=sys.stderr,
        )
        return 2

    from mcp_server import daemon_lifecycle as lc
    from mcp_server.daemon_service import ServiceError, ServiceUnsupportedError

    timeout = getattr(args, "timeout", lc.DEFAULT_TIMEOUT_S)
    try:
        if action == "status":
            st = lc.status()
            if getattr(args, "json", False):
                print(json.dumps(st, indent=2))
            else:
                _print_status(st)
            return 0 if st["running"] else 3
        if action == "start":
            _print_started(lc.start(port=args.port, timeout=timeout))
            return 0
        if action == "restart":
            _print_started(lc.restart(port=args.port, timeout=timeout))
            return 0
        if action == "stop":
            res = lc.stop(timeout=timeout)
            print(
                f"codevira daemon: {res['note']}"
                + (f" (pid {res['pid']})" if res.get("pid") and res["stopped"] else "")
            )
            return 0
        if action == "install":
            res = lc.install(port=args.port, timeout=timeout)
            kind = lc.ServiceCtl().kind
            print(f"{kind} installed: {res['plist']}")
            if res["running"]:
                print(f"daemon running: pid {res['pid']}, port {res['port']}")
            else:
                print(
                    f"{kind} installed but the daemon is not answering yet; check "
                    "`codevira daemon status`."
                )
            return 0
        if action == "uninstall":
            kind = lc.ServiceCtl().kind
            if lc.uninstall():
                print(f"{kind} removed (the daemon was stopped with it).")
            else:
                print(f"{kind} was not installed; nothing to remove.")
            return 0
        if action == "token":
            print(lc.token())
            return 0
        if action == "rotate-token":
            res = lc.rotate_token(timeout=timeout)
            print(res["token"])
            note = (
                "the running daemon was restarted"
                if res["restarted"]
                else "the running daemon uses it from the next request, no restart"
                if res["daemon_running"]
                else "the daemon is not running; it will use it when started"
            )
            print(
                f"(new token written; {note}. Update clients that cached the old one.)",
                file=sys.stderr,
            )
            return 0
    except ServiceUnsupportedError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (lc.DaemonError, ServiceError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"codevira daemon: unknown subcommand {action!r}.", file=sys.stderr)
    return 2
