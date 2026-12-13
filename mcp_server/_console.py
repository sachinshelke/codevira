"""Make the standard streams safe on Windows.

When output is captured (an IDE, a hook, a pipe), Windows encodes it with the
ANSI code page, usually cp1252, which cannot represent the box-drawing and
check-mark characters codevira prints, and cannot carry non-ASCII file paths
on stdin. macOS and Linux already default to UTF-8 and are left alone.
"""

from __future__ import annotations

import io
import os
import sys


def ensure_utf8_streams() -> None:
    """Switch stdin, stdout and stderr to UTF-8 on Windows. Never raises.

    Input is read as ``utf-8-sig``, which drops a leading byte-order mark:
    .NET and PowerShell prepend one to what they pipe in, and a hook that
    cannot parse its input allows the edit, so a BOM would have let a
    locked file be changed.
    """
    if sys.platform != "win32":
        return
    for stream, encoding in (
        (sys.stdin, "utf-8-sig"),
        (sys.stdout, "utf-8"),
        (sys.stderr, "utf-8"),
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue  # replaced by a test harness or detached (pythonw)
        try:
            reconfigure(encoding=encoding, errors="replace")
        except (OSError, ValueError):
            continue  # already read from, or closed: keep what we have


def keep_stdin_from_children() -> None:
    """Windows: give the MCP input pipe to this process alone. Never raises.

    While a read is pending on a pipe, any other process holding the same
    handle blocks as it starts up. The server is nearly always waiting for the
    next request, so a ``git`` it started inherited the pipe and never
    returned. The server now reads a private copy and children get ``NUL``.
    """
    if sys.platform != "win32":
        return
    try:
        private = os.dup(sys.stdin.fileno())  # not inherited by children
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)  # also moves the Win32 standard input handle
        os.close(null)
        sys.stdin = io.TextIOWrapper(
            io.open(private, "rb"), encoding="utf-8", errors="replace"
        )
    except (AttributeError, OSError, ValueError):
        return  # no usable input stream: nothing to protect
