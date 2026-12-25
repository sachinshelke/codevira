"""OS file locks that the kernel releases when the holding process dies.

POSIX uses ``fcntl.flock``. Windows uses ``LockFileEx``, which replaces the
earlier sentinel-file scheme: a killed process left the sentinel behind, so
every later write waited 5 s and then ran unlocked.

On Windows a locked data file must not be held open (it could not then be
replaced atomically), so the lock lives on a separate file: see
:func:`lock_path_for`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _LOCKFILE_FAIL_IMMEDIATELY = 0x1
    _LOCKFILE_EXCLUSIVE_LOCK = 0x2
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_IO_PENDING = 997

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL

    def try_lock(fd: int, *, exclusive: bool = True) -> bool:
        """Lock without waiting. False if another handle holds it."""
        flags = _LOCKFILE_FAIL_IMMEDIATELY
        if exclusive:
            flags |= _LOCKFILE_EXCLUSIVE_LOCK
        handle = msvcrt.get_osfhandle(fd)
        if _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(_Overlapped())):
            return True
        error = ctypes.get_last_error()
        if error in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
            return False
        raise ctypes.WinError(error)  # this filesystem cannot lock

    def unlock(fd: int) -> None:
        handle = msvcrt.get_osfhandle(fd)
        _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(_Overlapped()))

else:
    import fcntl

    def try_lock(fd: int, *, exclusive: bool = True) -> bool:
        """Lock without waiting. False if another descriptor holds it."""
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def lock_path_for(target: Path) -> Path:
    """The file to lock on Windows when ``target`` is a data file.

    A path already ending in ``.lock`` is a lock file itself. Data files in a
    project's ``.codevira/`` or ``.codevira-cache/`` get theirs under the
    gitignored ``.codevira-cache/locks/``, so nothing new shows in
    ``git status``. Anything else gets ``<name>.oslock`` beside it. (The
    suffix differs from the old sentinel's, so a leftover from an earlier
    version is ignored.)
    """
    if target.suffix == ".lock":
        return target
    target = Path(os.path.abspath(target))
    home = Path.home()
    for parent in target.parents:
        in_cache = parent.name == ".codevira-cache"
        # ~/.codevira is codevira's own home, not a project's memory.
        if in_cache or (parent.name == ".codevira" and parent.parent != home):
            root = parent.parent
            flat = "_".join(target.relative_to(root).parts)
            return root / ".codevira-cache" / "locks" / f"{flat}.lock"
    return target.with_name(f"{target.name}.oslock")
