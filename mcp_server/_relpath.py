"""One spelling for project-relative paths: forward slashes.

Git, the code graph, the fix history and shared decision records all have to
agree on it, or a lookup under one spelling misses what was stored under the
other.
"""

from __future__ import annotations

import os


def to_posix(path: str) -> str:
    """``path`` spelled with ``/``.

    Unchanged on macOS and Linux, where a backslash is part of a file name.
    """
    return path.replace("\\", "/") if os.sep == "\\" else path
