"""Process questions whose answers differ on Windows.

* ``os.kill(pid, 0)`` probes a process on POSIX. On Windows 0 is
  CTRL_C_EVENT, so the same call interrupts it.
* Windows has no ``ps`` and no SIGKILL.
* A virtual environment's ``python.exe`` on Windows is a launcher: it starts
  the real interpreter as its own child, with a different pid.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000
    _WAIT_OBJECT_0 = 0
    _ERROR_ACCESS_DENIED = 5
    _PROCESS_COMMAND_LINE_INFORMATION = 60

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    def _open(pid: int) -> Any:
        access = _QUERY_LIMITED_INFORMATION | _SYNCHRONIZE
        return _kernel32.OpenProcess(access, False, pid)

    def _exited(handle: Any) -> bool:
        # Signalled only once the process is gone for good. Its exit code is
        # set earlier, while it can still be holding its sockets and files.
        return _kernel32.WaitForSingleObject(handle, 0) == _WAIT_OBJECT_0


def pid_alive(pid: int) -> bool:
    """True if a process with this pid is running. Never signals it."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        handle = _open(pid)
        if not handle:
            # It exists but belongs to someone else.
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            return not _exited(handle)
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def command_line(pid: int) -> str:
    """The command line of a running process, or "" if it cannot be read."""
    if pid <= 0:
        return ""
    if sys.platform != "win32":
        try:
            return subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    handle = _open(pid)
    if not handle:
        return ""
    try:
        if _exited(handle):
            return ""
        query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
        query.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        size = wintypes.ULONG()
        # The first call fails and reports the buffer size it needs.
        query(handle, _PROCESS_COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(size))
        if not size.value:
            return ""
        buffer = ctypes.create_string_buffer(size.value)
        status = query(
            handle,
            _PROCESS_COMMAND_LINE_INFORMATION,
            buffer,
            size,
            ctypes.byref(size),
        )
        if status < 0:
            return ""
        text = _UnicodeString.from_buffer(buffer)
        if not text.Buffer:
            return ""
        return ctypes.wstring_at(text.Buffer, text.Length // 2)
    finally:
        _kernel32.CloseHandle(handle)


def terminate(pid: int, *, force: bool = False) -> None:
    """Ask the process to end; with ``force``, end it. Already gone is fine.

    Windows has no polite signal for a background process, so both forms end
    it at once. Ask a daemon to shut itself down first.
    """
    if not pid_alive(pid):
        return
    sig = signal.SIGTERM
    if force and sys.platform != "win32":
        sig = signal.SIGKILL
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        if pid_alive(pid):
            raise


def python_executable(env: dict[str, str]) -> str:
    """The program to start so the child's pid is the interpreter's pid.

    In a Windows virtual environment that is the base interpreter, told through
    ``env`` which environment to be (what ``multiprocessing`` does).
    """
    if sys.platform != "win32":
        return sys.executable
    executable = _with_console(sys.executable)
    base = getattr(sys, "_base_executable", None)
    if not base or os.path.normcase(_with_console(base)) == os.path.normcase(
        executable
    ):
        return executable
    env["__PYVENV_LAUNCHER__"] = executable
    return _with_console(base)


def _with_console(path: str) -> str:
    """``python.exe`` beside a ``pythonw.exe``. A child with no console would
    flash a window for every program it runs (git, for one)."""
    given = Path(path)
    console = given.with_name("python.exe")
    if given.name.lower() == "pythonw.exe" and console.is_file():
        return str(console)
    return path


def detached_popen_kwargs() -> dict[str, Any]:
    """``Popen`` arguments for a child that outlives us and shows no window."""
    if sys.platform == "win32":
        return {
            "creationflags": subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
        }
    return {"start_new_session": True}
