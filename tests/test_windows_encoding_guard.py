"""Every text file and text pipe codevira opens names its encoding.

Without one, Python uses the Windows ANSI code page (cp1252 and friends), so
memory written as UTF-8 reads back garbled or fails with UnicodeDecodeError.
macOS and Linux hide the mistake because their default is already UTF-8.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PACKAGES = ("mcp_server", "indexer")
TEXT = "“quotes” → ✓ café"


def _mode(call: ast.Call, position: int) -> str:
    for kw in call.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
            return str(kw.value.value)
    if len(call.args) > position and isinstance(call.args[position], ast.Constant):
        return str(call.args[position].value)
    return "r"


def _is_path_open(call: ast.Call) -> bool:
    """``something.open()`` or ``.open("r")``; not os.open / opener.open(url)."""
    if isinstance(call.func.value, ast.Name) and call.func.value.id in {
        "os",
        "tarfile",
        "webbrowser",
    }:
        return False
    if not call.args:
        return not call.keywords or {k.arg for k in call.keywords} <= {"mode"}
    first = call.args[0]
    return isinstance(first, ast.Constant) and str(first.value)[:1] in "rwax"


def _relies_on_locale(call: ast.Call) -> str | None:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    keywords = {kw.arg for kw in call.keywords}
    if "encoding" in keywords:
        return None
    if name == "read_text" and not call.args:
        return name
    if name == "write_text" and len(call.args) == 1:
        return name
    if name == "open" and isinstance(func, ast.Name) and "b" not in _mode(call, 1):
        return name
    if name == "open" and isinstance(func, ast.Attribute) and _is_path_open(call):
        return None if "b" in _mode(call, 0) else name
    if name == "fdopen" and "b" not in _mode(call, 1):
        return name
    if name in {"FileHandler", "RotatingFileHandler", "TextIOWrapper"}:
        return name
    if name in {"run", "Popen", "check_output"} and keywords & {
        "text",
        "universal_newlines",
    }:
        return f"subprocess.{name}"
    return None


def test_no_text_io_relies_on_the_locale_encoding():
    offenders = []
    for package in PACKAGES:
        for path in sorted((REPO / package).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    found = _relies_on_locale(node)
                    if found:
                        where = path.relative_to(REPO).as_posix()
                        offenders.append(f"{where}:{node.lineno} {found}")

    assert not offenders, "pass encoding= here:\n" + "\n".join(offenders)


def _run_without_utf8_mode(project: Path, script: str) -> str:
    """Run ``script`` the way a stock Windows install runs codevira."""
    env = {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONIOENCODING": "utf-8",
        "CODEVIRA_PROJECT_DIR": str(project),
    }
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".codevira").mkdir(parents=True)
    (root / ".codevira" / "config.yaml").write_text(
        "project:\n  name: enc\n", encoding="utf-8"
    )
    return root


def test_roadmap_round_trips_non_ascii_text(tmp_path):
    root = _project(tmp_path)

    out = _run_without_utf8_mode(
        root,
        "from mcp_server.tools import roadmap\n"
        f"roadmap.update_next_action({TEXT!r})\n"
        "print(roadmap.get_roadmap()['current_phase']['next_action'])\n",
    )

    assert out.strip() == TEXT


def test_roadmap_saved_in_the_ansi_code_page_is_read_whole(tmp_path):
    """A user who edited roadmap.yaml in an old editor keeps their text."""
    root = _project(tmp_path)
    (root / ".codevira" / "roadmap.yaml").write_bytes(
        "project: enc\ncurrent_phase:\n  number: 1\n  name: Start\n"
        "  status: pending\n  next_action: café — “done”\n".encode("cp1252")
    )

    out = _run_without_utf8_mode(
        root,
        "from mcp_server.tools import roadmap\n"
        "print(roadmap.get_roadmap()['current_phase']['next_action'])\n",
    )

    assert out.strip() == "café — “done”"


def test_playbook_saved_in_the_ansi_code_page_is_read_whole(tmp_path):
    root = _project(tmp_path)
    folder = root / ".codevira" / "playbooks" / "commit"
    folder.mkdir(parents=True)
    (folder / "team.md").write_bytes("Rule — café “first”".encode("cp1252"))
    (folder / "utf8.md").write_bytes(TEXT.encode("utf-8"))

    out = _run_without_utf8_mode(
        root,
        "from mcp_server.tools.playbook import get_playbook\n"
        "for rule in get_playbook('commit')['rules']:\n"
        "    if rule['source'] == 'project_override':\n"
        "        print(rule['content'])\n",
    )

    assert out.splitlines() == ["Rule — café “first”", TEXT]
