"""project_binding.py — resolve the active project from the MCP client.

The binding bug this fixes: a **user-scope** codevira MCP server (one
shared entry in the IDE config, launched with no ``cwd`` and no
``--project-dir`` / ``CODEVIRA_PROJECT_DIR``) has no project binding. It
falls through to cwd discovery and resolves to whatever directory the
server process happened to inherit — frequently the WRONG project. The
symptom is cross-project memory contamination (decisions/graph/sessions
read from project A while the user is working in project B).

The fix: when the server is not explicitly pinned, ask the MCP client
for its workspace **roots** (which every modern client — Claude Code,
Cursor — exposes) and bind to the real project. Pure helpers
here are unit-tested; the server wires :func:`resolve_project_root_from_roots`
into ``call_tool`` (once per process, best-effort, never blocking).
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)


def root_uri_to_path(uri: str | None) -> Path | None:
    """Convert an MCP root URI to a Path, cross-platform.

    Handles the three real-world ``file://`` shapes (Cursor runs
    on Windows, so these matter):
      - POSIX:           ``file:///Users/x/proj``     -> ``/Users/x/proj``
      - Windows drive:   ``file:///C:/Users/x/proj``  -> ``C:/Users/x/proj``
        (urlparse leaves a spurious leading slash before the drive letter)
      - Windows UNC:     ``file://host/share/proj``   -> ``//host/share/proj``
        (the authority lands in ``netloc``; dropping it would mis-bind)

    ``localhost`` / empty authority is treated as local. Returns None for
    empty input or a non-``file://`` scheme (a remote root we can't map).

    Args:
        uri: The root's URI string, or None.

    Returns:
        The local filesystem Path, or None when unmappable.
    """
    if not uri:
        return None
    s = str(uri)
    if s.startswith("file://"):
        parsed = urlparse(s)
        netloc = parsed.netloc
        path = unquote(parsed.path)
        if re.match(r"[A-Za-z]:", netloc):
            # file://C:\... or file://C:/... (a drive letter is not a host).
            path = netloc + path
        elif netloc and netloc.lower() != "localhost":
            # UNC: file://host/share/... -> //host/share/... (keep the host).
            path = f"//{netloc}{path}"
        elif len(path) >= 3 and path[0] == "/" and path[1].isalpha() and path[2] == ":":
            # Windows drive: /C:/Users/... -> C:/Users/...
            path = path[1:]
        if not path:
            return None
        s = path
    elif "://" in s:
        # Some non-local scheme — not a local project root.
        return None
    try:
        return Path(s)
    except (ValueError, OSError):
        return None


def pick_project_root(candidates: list[Path | None]) -> Path | None:
    """Choose the best project root from candidate workspace roots.

    Each candidate that is a real directory and not a refused system root is
    first resolved to its **enclosing** initialized codevira project (a
    workspace root is often a subdirectory of the project — see below), and
    duplicates are dropped. Then, in preference order:
      1. a root that has a ``.codevira/`` dir (an initialized codevira
         project);
      2. a root that has a ``.git/`` dir (a repo);
      3. the first valid root.

    Args:
        candidates: Candidate roots (None entries are ignored).

    Returns:
        The chosen project root, or None if none are usable.
    """
    from mcp_server.paths import is_invalid_project_root

    valid: list[Path] = []
    for c in candidates:
        if c is None:
            continue
        try:
            if not c.is_dir():
                continue
            if is_invalid_project_root(c) is not None:
                continue
        except OSError:
            continue
        valid.append(c)

    if not valid:
        return None

    # A workspace root can be a SUBDIRECTORY of the project. Claude Code
    # advertises the literal session cwd, so opening ``~/repo/packages/web``
    # yields that path and not ``~/repo`` (measured against 2.1.221, D00013U).
    # Resolve each candidate to its enclosing codevira project BEFORE
    # classifying: otherwise such a root matches neither branch below, falls
    # through to ``valid[0]``, and choose_binding keeps the inherited cwd —
    # the wrong project, which is the bug roots-binding exists to fix. This is
    # the same "two layers disagreeing about what a project is" split already
    # called out in _is_git_repo, on the walk-up axis instead.
    #
    # ORPHAN roots only — a root carrying either marker keeps its own identity.
    # Without that guard, `codevira init` in ~/Projects would make every repo
    # under it resolve to ~/Projects, merging unrelated projects' memory into
    # one store. The walk is for roots with NO project identity of their own.
    #
    # Deliberately the ``.codevira`` walk, not the generic marker walk in
    # paths._discover_project_root: stopping at a bare ``.git`` would let
    # choose_binding rule 2 auto-init ``.codevira`` at a monorepo root the user
    # never opted into. resolve_project_from_file_path refuses $HOME and system
    # tops, which is load-bearing here — ``~/.codevira`` ALWAYS exists, so an
    # unguarded walk would bind every marker-less folder to $HOME (v1.8.0).
    walked: list[Path] = []
    for c in valid:
        if _has_codevira(c) or _is_git_repo(c):
            target = c
        else:
            target = _enclosing_project_within_repo(c) or c
        if target not in walked:
            # Two subdirs of one repo are ONE project, not an ambiguous
            # multi-root workspace — de-dupe before the ambiguity check.
            walked.append(target)
    valid = walked

    codevira_roots = [c for c in valid if _has_codevira(c)]
    if len(codevira_roots) > 1:
        # Lane-A safety net (v3.7.0): a multi-root workspace with 2+ initialized
        # codevira projects is AMBIGUOUS — we still pick deterministically (the
        # first) so behavior is unchanged, but we no longer do it SILENTLY. The
        # user can pin the intended one with --project-dir / CODEVIRA_PROJECT_DIR.
        logger.warning(
            "project binding is ambiguous: %d workspace roots have a .codevira/ "
            "(%s). Binding to the first (%s). Pin the intended project with "
            "`--project-dir` or CODEVIRA_PROJECT_DIR to remove the ambiguity.",
            len(codevira_roots),
            ", ".join(str(c) for c in codevira_roots),
            codevira_roots[0],
        )
    if codevira_roots:
        return codevira_roots[0]
    for c in valid:
        if _is_git_repo(c):
            return c
    return valid[0]


def _enclosing_project_within_repo(start: Path) -> Path | None:
    """Nearest ancestor with ``.codevira/`` — but never across a repo boundary.

    A workspace root can be a subdirectory of the project (Claude Code
    advertises the literal session directory), so an orphan root has to be
    walked up to find its project. The walk MUST stop at the first ancestor
    carrying ``.git``:

        ~/Projects/.codevira            <- `codevira init` was run up here
        ~/Projects/myapp/.git           <- but myapp is its own repo
        ~/Projects/myapp/src            <- opening this must bind to myapp

    Without the stop, ``src`` resolves to ``~/Projects`` and every sibling
    repo underneath shares one decision store — cross-project memory bleed,
    which is the exact failure this whole binding path exists to prevent.
    ``resolve_project_from_file_path`` deliberately has no such boundary (it
    serves Claude Desktop, where the tool-call path is the only signal), so
    this is a separate walk rather than a parameter on that one.

    Returns None when no enclosing project is found before the boundary; the
    caller then keeps the original candidate.
    """
    from mcp_server.paths import is_invalid_project_root

    try:
        chain = [start, *start.parents]
    except (OSError, ValueError):
        return None
    for cand in chain:
        try:
            if is_invalid_project_root(cand) is not None:
                continue  # never $HOME / a system top — ~/.codevira always exists
            if _has_codevira(cand):
                return cand
            if cand != start and _is_git_repo(cand):
                # A repo with no .codevira of its own: THIS is the project, and
                # the walk stops here rather than continuing to some
                # .codevira above. Returning the repo root (not None, not the
                # original subdirectory) is what ``paths._discover_project_root``
                # has always done for cwd — treating .git as a project marker —
                # so the two layers now agree instead of answering "what
                # project is this path in?" differently, which is the same
                # split ``_is_git_repo`` was written to close.
                #
                # It cannot auto-init somewhere unwanted on its own:
                # ``choose_binding`` rule 2 still requires that cwd is not
                # already an initialized project before it will bind a bare
                # repo.
                return cand
        except OSError:
            continue
    return None


def _is_git_repo(path: Path) -> bool:
    """True if ``path`` is a git working tree.

    Uses ``.exists()``, NOT ``.is_dir()``. In a **worktree** or a **submodule**
    ``.git`` is a FILE containing ``gitdir: <path>``, not a directory — so an
    ``is_dir()`` check silently classified them as "not a repo". The binder then
    declined to bind and the server kept its inherited cwd, i.e. the wrong
    project. It also disagreed with ``paths._discover_project_root``, which
    treats ``.git`` as a marker via ``.exists()`` and accepts worktrees — two
    layers answering "is this a project?" differently.
    """
    return (path / ".git").exists()


def _has_codevira(path: Path) -> bool:
    try:
        return (path / ".codevira").is_dir()
    except OSError:
        return False


def ambiguous_codevira_roots(candidates: list[Path | None]) -> list[Path]:
    """Return the initialized-codevira roots among ``candidates`` when there is
    MORE THAN ONE (i.e. the binding is ambiguous); otherwise an empty list.

    Pure + unit-testable. Callers use this to surface the ambiguity (e.g. in
    ``get_session_context``) so a silently-wrong multi-root binding becomes a
    visible, correctable event rather than a guess."""
    roots: list[Path] = []
    for c in candidates:
        if c is None:
            continue
        try:
            if c.is_dir() and _has_codevira(c):
                roots.append(c)
        except OSError:
            continue
    return roots if len(roots) > 1 else []


def is_initialized_codevira_project(path: Path | None) -> bool:
    """True if ``path`` is an already-initialized codevira project.

    Used as the conservative gate for RE-binding a running server: we
    only override the current project binding when the target is certain
    to be an established codevira project (has a ``.codevira/`` dir). This
    prevents a monorepo workspace root (``.git`` but no ``.codevira``) or
    a fresh repo from hijacking a working setup — those keep whatever the
    server already resolved.

    Args:
        path: A candidate project root, or None.

    Returns:
        True only when ``path`` exists and contains ``.codevira/``.
    """
    if path is None:
        return False
    try:
        return (path / ".codevira").is_dir()
    except OSError:
        return False


async def resolve_project_root_from_roots(
    session: Any,
    *,
    timeout: float = 2.0,
) -> Path | None:
    """Query the MCP client's workspace roots and return the best project.

    Best-effort and bounded: a client that doesn't support roots, errors,
    or is slow yields None (the caller then falls back to cwd discovery).
    Never raises.

    Args:
        session: The MCP server session (must expose async ``list_roots``).
        timeout: Max seconds to wait for the client's roots reply.

    Returns:
        The resolved project root, or None.
    """
    try:
        result = await asyncio.wait_for(session.list_roots(), timeout)
    except Exception:  # noqa: BLE001 — best-effort (timeout, no-roots, transport)
        return None
    roots = getattr(result, "roots", None) or []
    # Return the RAW best workspace root. The bind/no-bind decision — incl.
    # the conservative monorepo / fresh-project gating — lives in
    # ``choose_binding`` so the caller can weigh it against cwd resolution.
    return pick_project_root([root_uri_to_path(getattr(r, "uri", None)) for r in roots])


def choose_binding(
    workspace_root: Path | None,
    cwd_root: Path | None,
) -> Path | None:
    """Decide which project a running server should bind to.

    Given the client's chosen workspace root (from
    :func:`resolve_project_root_from_roots`) and what cwd discovery
    currently resolves to, return the root to bind to, or None to keep the
    existing cwd binding.

    Rules:
      1. ``workspace_root`` has ``.codevira`` -> bind (an established
         codevira project; the client's workspace IS the project).
      2. ``workspace_root`` is a ``.git`` repo AND ``cwd_root`` is NOT an
         initialized codevira project -> bind (a brand-new project; this
         prevents auto-initing ``.codevira`` in the wrong inherited cwd).
         The cwd guard protects the monorepo-subdir case: if cwd already
         points at a real ``.codevira`` project, we never override it.
      3. otherwise -> None (keep cwd).

    Known limitation (documented; ``codevira doctor`` surfaces the binding):
    if cwd already resolves to a DIFFERENT initialized codevira project and
    the fresh workspace has no ``.codevira`` yet, rule 3 keeps cwd to avoid
    hijacking — pin ``--project-dir`` for that case.

    Args:
        workspace_root: The client's workspace root, or None.
        cwd_root: The project root cwd discovery resolves to, or None.

    Returns:
        The root to bind to, or None to keep the cwd binding.
    """
    if workspace_root is None:
        return None
    if is_initialized_codevira_project(workspace_root):
        return workspace_root
    try:
        # .exists() not .is_dir() — in a worktree/submodule `.git` is a file.
        # See _is_git_repo.
        is_repo = _is_git_repo(workspace_root)
    except OSError:
        is_repo = False
    if is_repo and not is_initialized_codevira_project(cwd_root):
        return workspace_root
    return None


def resolve_project_from_file_path(file_path: str | None) -> Path | None:
    """Find the initialized codevira project that contains ``file_path``.

    Walks up from the file's directory to the first ancestor that has a
    ``.codevira/`` dir (and is not a refused system root). Used by GLOBAL
    clients with no per-conversation workspace signal (Claude Desktop) to
    drive memory by the project the user is actually working in — the tool
    call's path is the only project signal available there.

    Works on a path string even if the file doesn't exist yet (new file):
    only the ancestor directories are stat'd. Returns None for empty input
    or when no enclosing codevira project is found.

    Args:
        file_path: A file or directory path from a tool call, or None.

    Returns:
        The enclosing initialized codevira project root, or None.
    """
    if not file_path:
        return None
    from mcp_server.paths import is_invalid_project_root

    try:
        p = Path(file_path)
    except (OSError, ValueError):
        return None
    try:
        is_dir = p.is_dir()
    except OSError:
        is_dir = False
    start = p if is_dir else p.parent
    for cand in [start, *start.parents]:
        try:
            if (cand / ".codevira").is_dir() and is_invalid_project_root(cand) is None:
                return cand
        except OSError:
            continue
    return None
