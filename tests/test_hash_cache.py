"""The stat-keyed hash cache must never return a stale hash."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from indexer import graph_generator as gg
from indexer.index_codebase import _compute_hash


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _old(path: Path, secs_ago: int) -> None:
    t = os.stat(path).st_mtime - secs_ago
    os.utime(path, (t, t))


def test_unchanged_file_is_served_from_cache(tmp_path, monkeypatch):
    f = tmp_path / "a.py"
    f.write_bytes(b"x = 1\n")
    _old(f, 100)
    assert gg._file_sha256(str(f)) == _sha(b"x = 1\n")
    reads = []
    real_open = open
    monkeypatch.setattr(
        "builtins.open", lambda *a, **k: reads.append(a[0]) or real_open(*a, **k)
    )
    assert gg._file_sha256(str(f)) == _sha(b"x = 1\n")
    assert reads == []


def test_content_change_with_new_mtime_is_rehashed(tmp_path):
    f = tmp_path / "a.py"
    f.write_bytes(b"x = 1\n")
    _old(f, 100)
    gg._file_sha256(str(f))
    f.write_bytes(b"x = 2\n")  # same size, new mtime
    _old(f, 50)
    assert gg._file_sha256(str(f)) == _sha(b"x = 2\n")


def test_racy_same_size_same_mtime_edit_is_rehashed(tmp_path):
    f = tmp_path / "a.py"
    f.write_bytes(b"x = 1\n")
    st = os.stat(f)
    gg._file_sha256(str(f))  # hashed right after the write: racy
    f.write_bytes(b"x = 2\n")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # identical size + mtime
    assert gg._file_sha256(str(f)) == _sha(b"x = 2\n")


def test_missing_file(tmp_path):
    assert gg._file_sha256(str(tmp_path / "gone.py")) is None
    try:
        _compute_hash(tmp_path / "gone.py")
    except FileNotFoundError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected FileNotFoundError")


def test_ts_import_specifiers_follow_file_content(tmp_path):
    """The specifier cache is keyed by content: an edited import is re-read."""
    from indexer import imports

    (tmp_path / "a.ts").write_text("export const a = 1;\n")
    (tmp_path / "b.ts").write_text("export const b = 1;\n")
    f = tmp_path / "main.ts"
    f.write_text("import { a } from './a';\n")
    _old(f, 100)
    assert imports.extract_imports(str(f), str(tmp_path)) == ["a.ts"]
    f.write_text("import { b } from './b';\n")
    _old(f, 50)
    assert imports.extract_imports(str(f), str(tmp_path)) == ["b.ts"]
