"""Folders that must never become a codevira project on Windows."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from mcp_server import paths

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="drive letters and Windows system folders"
)


def _env_dir(name: str) -> str:
    return os.environ.get(name) or rf"C:\{name}"


SYSTEM_DRIVE = os.environ.get("SystemDrive", "C:")


@pytest.mark.parametrize(
    "folder",
    [
        SYSTEM_DRIVE + "\\",
        SYSTEM_DRIVE.lower() + "/",
        "\\\\?\\" + SYSTEM_DRIVE + "\\",
        "Z:\\",
        r"\\server\share",
        _env_dir("SystemRoot"),
        _env_dir("SystemRoot") + r"\System32",
        _env_dir("SystemRoot").upper() + "\\",
        "\\\\?\\" + _env_dir("SystemRoot"),
        _env_dir("ProgramFiles"),
        _env_dir("ProgramFiles(x86)"),
        _env_dir("ProgramData"),
    ],
)
def test_system_folders_are_refused(folder):
    assert paths.is_invalid_project_root(Path(folder)) is not None


def test_profile_and_its_parent_are_refused_in_any_case(tmp_path, monkeypatch):
    home = tmp_path / "Users" / "Jane Doe"
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    for folder in (home, Path(str(home).upper()), home.parent):
        assert paths.is_invalid_project_root(folder) is not None


def test_ordinary_project_folders_are_accepted(tmp_path, monkeypatch):
    home = tmp_path / "Users" / "Jane Doe"
    project = home / "code" / "app"
    project.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    for folder in (
        project,
        Path(SYSTEM_DRIVE + r"\DEVLOP\some project"),
        tmp_path / "scratch",
        _env_dir("ProgramFiles") + "-mine",
    ):
        assert paths.is_invalid_project_root(Path(folder)) is None, folder


def test_discovery_never_climbs_to_the_drive_root(monkeypatch, tmp_path):
    """A marker at C:\\ must not adopt every marker-less folder below it."""
    drive = Path(tmp_path.anchor)
    start = tmp_path / "no markers here"
    start.mkdir()
    real_exists = Path.exists

    def exists(self):
        if self == drive / ".codevira":
            return True
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)

    assert paths._discover_project_root(start) != drive
