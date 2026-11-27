"""Single source of truth for "is this directory part of the project's source?".

Every walker that enumerates project source (the graph generator, the
incremental change scan, ``discover_source_files``, language detection, the
file-watcher event filter) goes through this module, so they cannot disagree
about what is in the project. They used to: each carried its own skip list,
and none of them knew about nested checkouts.

What is excluded, in addition to each caller's own name-based skip list
(``node_modules``, ``.venv``, ...):

* ``.claude/worktrees`` and ``.worktrees`` — where Claude Code and git
  tooling park linked worktrees, at any depth below the root.
* Any directory BELOW the root that contains a ``.git`` entry, file or
  directory. A linked worktree has a ``.git`` *file*; a clone or submodule
  has a ``.git`` directory. Either is another checkout, with its own memory,
  not part of this project. On one real project 92% of the index was copies
  of the same code from worktrees.

The project root's own ``.git`` is the root, never an exclusion — a project
checked out as a worktree must still index itself.

This module is deliberately dependency-free (stdlib only) so any layer can
import it.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

#: Relative path suffixes (as part tuples) that are always excluded.
NESTED_CHECKOUT_SUFFIXES: tuple[tuple[str, ...], ...] = (
    (".claude", "worktrees"),
    (".worktrees",),
)


def _matches_suffix(parts: tuple[str, ...]) -> bool:
    return any(
        len(parts) >= len(sfx) and parts[-len(sfx) :] == sfx
        for sfx in NESTED_CHECKOUT_SUFFIXES
    )


def has_git_entry(directory: str | os.PathLike[str]) -> bool:
    """True if ``directory`` contains a ``.git`` file or directory."""
    return os.path.lexists(os.path.join(directory, ".git"))


def is_nested_checkout(
    root: str | os.PathLike[str], directory: str | os.PathLike[str]
) -> bool:
    """True if ``directory`` (below ``root``) is a worktree/nested checkout.

    ``directory`` equal to ``root`` is never excluded.
    """
    root_s = os.path.normpath(os.fspath(root))
    dir_s = os.path.normpath(os.fspath(directory))
    if dir_s == root_s:
        return False
    try:
        rel = os.path.relpath(dir_s, root_s)
    except ValueError:  # different drive on Windows
        return False
    if rel == "." or rel.startswith(".."):
        return False
    parts = tuple(Path(rel).parts)
    return _matches_suffix(parts) or has_git_entry(dir_s)


def prune_dirnames(
    root: str | os.PathLike[str],
    current: str | os.PathLike[str],
    dirnames: list[str],
    skip_names: Iterable[str] = (),
    on_pruned: Callable[[str, str], None] | None = None,
) -> None:
    """Prune ``dirnames`` IN PLACE (the ``os.walk`` contract).

    Drops names in ``skip_names`` and nested checkouts. ``on_pruned(path, why)``
    is told about each one (``why`` is the skip name, or ``"nested checkout"``).
    """
    skip = skip_names if isinstance(skip_names, (set, frozenset)) else set(skip_names)
    kept: list[str] = []
    for name in dirnames:
        full = os.path.join(current, name)
        if name in skip:
            if on_pruned:
                on_pruned(full, name)
            continue
        if is_nested_checkout(root, full):
            if on_pruned:
                on_pruned(full, "nested checkout")
            continue
        kept.append(name)
    dirnames[:] = kept


def walk_project(
    root: str | os.PathLike[str],
    skip_names: Iterable[str] = (),
    on_pruned: Callable[[str, str], None] | None = None,
    start: str | os.PathLike[str] | None = None,
) -> Iterator[tuple[str, list[str], list[str]]]:
    """``os.walk`` over the project that never descends into excluded dirs.

    ``start`` walks a sub-directory (a watched dir) while still judging
    exclusions relative to ``root``. Symlinked directories are not followed.
    Errors on unreadable directories are swallowed, as ``os.walk`` does by
    default.
    """
    skip = frozenset(skip_names)
    begin = os.fspath(start) if start is not None else os.fspath(root)
    if start is not None and is_excluded_path(root, begin, skip):
        return
    for dirpath, dirnames, filenames in os.walk(begin):
        prune_dirnames(root, dirpath, dirnames, skip, on_pruned)
        yield dirpath, dirnames, filenames


def is_excluded_path(
    root: str | os.PathLike[str],
    path: str | os.PathLike[str],
    skip_names: Iterable[str] = (),
) -> bool:
    """True if ``path`` (a file or directory) lies inside an excluded directory.

    Checks every ancestor between ``root`` and ``path`` (the path itself is
    judged too when it is a directory). Used by single-path callers: the
    watcher's event filter and explicit file requests. A path outside
    ``root`` is not this module's business and returns False.
    """
    skip = skip_names if isinstance(skip_names, (set, frozenset)) else set(skip_names)
    root_s = os.path.normpath(os.fspath(root))
    path_s = os.path.normpath(os.fspath(path))
    try:
        rel = os.path.relpath(path_s, root_s)
    except ValueError:
        return False
    if rel == "." or rel == ".." or rel.startswith(".." + os.sep):
        return False
    parts = Path(rel).parts
    current = root_s
    # Every directory component; the last one is the file itself unless the
    # path is a directory.
    last_is_dir = os.path.isdir(path_s)
    dir_parts = parts if last_is_dir else parts[:-1]
    for i, name in enumerate(dir_parts):
        current = os.path.join(current, name)
        if name in skip:
            return True
        if _matches_suffix(tuple(dir_parts[: i + 1])) or has_git_entry(current):
            return True
    return False


def count_files(directory: str | os.PathLike[str]) -> int:
    """Count files under ``directory`` without pruning (diagnostics only)."""
    total = 0
    for _dp, _dn, fns in os.walk(directory):
        total += len(fns)
    return total
