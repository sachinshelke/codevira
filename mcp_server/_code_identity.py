"""Has the installed codevira been replaced under this running process?

`pipx upgrade codevira` (or any reinstall) rewrites the package files while
servers started by AI tools keep running. Python has already imported part of
the old code; every later lazy import then loads NEW modules into an OLD
process. Seen on 2026-11-28: a 4.2.0 server's watcher imported the 4.3.0
graph generator, which called a method the 4.2.0 SQLiteGraph (already in
memory) does not have. Worse than a crash would be a mixed-version WRITE to
memory.

So a process records an identity of its package at import time and compares
before risky work. The identity is the version string plus the identity of
``mcp_server/__init__.py`` on disk (inode, mtime, size), so a reinstall of the
same version number is caught too. Stdlib only, one ``stat`` per check.

Import this module at process start (``server.py`` does): its baseline is the
code that process actually loaded.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: Test hook (shared with the daemon's upgrade watcher): read the identity from
#: this file instead of the real package's ``__init__.py``.
VERSION_FILE_ENV = "CODEVIRA_DAEMON_VERSION_FILE"
_VERSION_RE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.M)


def _init_file() -> Path:
    override = os.environ.get(VERSION_FILE_ENV, "").strip()
    if override:
        return Path(override)
    return Path(__file__).with_name("__init__.py")


def signature() -> str | None:
    """``"<version>|<inode>|<mtime_ns>|<size>"`` of the package on disk, or None."""
    path = _init_file()
    try:
        st = path.stat()
        m = _VERSION_RE.search(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    version = m.group(1) if m else "?"
    return f"{version}|{st.st_ino}|{st.st_mtime_ns}|{st.st_size}"


def version_of(sig: str | None) -> str:
    return sig.split("|", 1)[0] if sig else "?"


STARTUP_SIGNATURE: str | None = signature()


def replaced() -> bool:
    """True when the package on disk is no longer the one this process loaded."""
    now = signature()
    return (
        STARTUP_SIGNATURE is not None and now is not None and now != STARTUP_SIGNATURE
    )


def upgraded_payload(tool_name: str) -> dict[str, object]:
    """What a tool call returns from a process whose code was replaced."""
    return {
        "error": "codevira_upgraded",
        "recorded": False,
        "tool": tool_name,
        "message": (
            f"Codevira was reinstalled or upgraded (now "
            f"{version_of(signature())}) while this server, started with "
            f"{version_of(STARTUP_SIGNATURE)}, kept running. Mixing old and new "
            "code could damage memory, so nothing was read or written. Restart "
            "your AI tool so it starts the new version."
        ),
        "fix_command": "restart your AI tool",
    }
