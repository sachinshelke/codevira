"""Symlink creation for tests that need one.

Windows only lets an account create symlinks with Developer Mode or admin
rights. Where it may (including CI), these tests run in full.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:  # ERROR_PRIVILEGE_NOT_HELD
            raise
        pytest.skip("this Windows account may not create symlinks")
