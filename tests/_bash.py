"""Finding a bash that can run this checkout's shell scripts.

On Windows, ``subprocess.run(["bash", ...])`` does not follow PATH: the
process loader searches System32 first, so the bare name starts WSL's
launcher (``C:\\Windows\\System32\\bash.exe``). That bash runs inside a
Linux VM, cannot see ``C:\\...`` paths, and on a machine without a Linux
distro fails with ``execvpe(/bin/bash) failed``. Git for Windows ships the
bash these scripts are written for, so tests use that one by full path.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def _is_wsl_launcher(path: Path) -> bool:
    lowered = str(path).lower()
    return "system32" in lowered or "windowsapps" in lowered


def find_bash() -> str | None:
    """Full path to a usable bash, or None when the machine has none."""
    if sys.platform != "win32":
        return shutil.which("bash")
    candidates: list[Path] = []
    git = shutil.which("git")
    if git:
        # git.exe lives in <Git>\cmd, <Git>\bin or <Git>\mingw64\bin.
        for root in list(Path(git).resolve().parents)[:3]:
            candidates += [root / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"]
    on_path = shutil.which("bash")
    if on_path:
        candidates.append(Path(on_path))
    for candidate in candidates:
        if candidate.is_file() and not _is_wsl_launcher(candidate):
            return str(candidate)
    return None


BASH = find_bash()
