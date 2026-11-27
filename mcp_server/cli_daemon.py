"""``codevira daemon`` subcommands.

Only ``run`` exists. Lifecycle management (launchd install, start/stop/status)
belongs beside it as further ``daemon_action`` values: add a branch below and a
sub-parser in ``cli.py``; ``run`` itself should not need to change.
"""

from __future__ import annotations

import sys


def cmd_daemon(args) -> int:
    action = getattr(args, "daemon_action", None)
    if action == "run":
        from mcp_server.daemon import run_daemon

        return run_daemon(port=args.port)
    print(
        "codevira daemon: missing subcommand. Try `codevira daemon run`.",
        file=sys.stderr,
    )
    return 2
