"""Make the standard streams safe on Windows.

When output is captured (an IDE, a hook, a pipe), Windows encodes it with the
ANSI code page, usually cp1252, which cannot represent the box-drawing and
check-mark characters codevira prints, and cannot carry non-ASCII file paths
on stdin. macOS and Linux already default to UTF-8 and are left alone.
"""

from __future__ import annotations

import sys


def ensure_utf8_streams() -> None:
    """Switch stdin, stdout and stderr to UTF-8 on Windows. Never raises."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue  # replaced by a test harness or detached (pythonw)
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue  # already read from, or closed: keep what we have
