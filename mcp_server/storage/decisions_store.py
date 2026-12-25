"""
decisions_store.py — high-level facade over decisions.jsonl + manifest + FTS5.

This is the module the MCP tools call. It hides the wire format and
the multiple write targets (decisions.jsonl + manifest.yaml + FTS5
index) behind a clean "decisions API."

API:

  record(decision, ...)         → new id  (single)
  record_many(records)          → list of new ids
  get(id)                       → full decision dict (with amendments
                                  applied) or None
  list_all(filters)             → {count, total, has_more, decisions}
  search(query, limit)          → ranked digest records with snippets
  list_tags_with_counts()       → {tags: [{tag, count}, ...]}
  mark_protected(id)            → bool
  supersede(old_id, new_text)   → {success, old_id, new_id, reason}
  rebuild_indexes()             → manifest + digest + FTS5 full rebuild
                                  (called by `codevira sync`)

Append-only contract: every write APPENDS to decisions.jsonl. "Mutations"
(mark_protected, supersede) append AMENDMENT lines that reference the
original by id. The read path merges amendments in order so callers
always see the current state.

Failure-mode policy (P9 — never block user write on cache failure):

- Append to decisions.jsonl FIRST (the canonical store).
- Then update manifest + FTS5 incrementally.
- If manifest/FTS5 update fails (disk full, lock contention), log a
  warning but return success. The user's decision is persisted.
- A subsequent ``rebuild_indexes()`` (or ``codevira sync``) reconciles.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp_server.retrieval import score as retrieval_score
from mcp_server.storage import (
    digest,
    fts5_index,
    jsonl_store,
    manifest,
    origin,
    paths,
    reconcile,
    sanitize,
    text as text_util,
    uid as uid_mod,
)
from mcp_server._relpath import to_posix

logger = logging.getLogger(__name__)


#: Process-stable fallback id. Minted once per process so that, absent any
#: live session marker, every write from one process at least shares an id.
_PROCESS_SESSION_ID: str | None = None


def _request_session_id() -> str | None:
    try:
        from mcp_server.paths import current_request_session

        return current_request_session()
    except Exception:  # noqa: BLE001 — never raises, see default_session_id
        return None


def default_session_id(project_root: Path | None = None) -> str:
    """Resolve the current session id when the caller didn't supply one.

    v3.0.1 replaced a literal ``"ad-hoc"`` with ``ad-hoc-<random>`` to stop
    concurrent IDEs colliding into one bucket. That fixed collisions and
    created the opposite defect: a fresh id was minted on EVERY call, so
    nothing could ever be correlated. Measured before this fix — 754
    activity rows carrying 754 distinct session ids, and **0 of 116
    decisions shared a session with an edit row**. Session-scoped features
    (working memory, skill induction, anchor derivation) were therefore
    joining on a key that was unique by construction.

    4.0 resolution order:

    1. The live hook session recorded by ``session_log_enforcer`` on
       SESSION_START in ``.codevira-cache/active_sessions.jsonl``. This is
       the real client session id, shared by every process the client
       spawns — the only handle that spans the MCP server and the hooks.
    2. A process-stable ``ad-hoc-<random>``, so writes from a single
       process still correlate.

    Never raises: any read failure falls through to (2).
    """
    # A daemon request that named its session (X-Codevira-Session) wins over
    # everything: the marker file below is per-project, so on a shared daemon
    # it would hand every agent on that project the same id.
    declared = _request_session_id()
    if declared:
        return declared

    try:
        marker = paths.codevira_cache_dir(project_root) / "active_sessions.jsonl"
        if marker.is_file():
            latest: str | None = None
            with marker.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    # A line of `null`, `"abc"` or `[1,2]` PARSES, so catching
                    # JSONDecodeError alone was not enough: `.get` on the
                    # result raised AttributeError straight through the
                    # `except OSError` below, out of a function documented to
                    # never raise — and record() calls this unconditionally,
                    # so one malformed marker line failed every write.
                    if not isinstance(row, dict):
                        continue
                    sid = row.get("session_id")
                    if sid:
                        latest = str(sid)
            if latest:
                return latest
    except (OSError, ValueError):
        pass

    global _PROCESS_SESSION_ID
    if _PROCESS_SESSION_ID is None:
        _PROCESS_SESSION_ID = f"ad-hoc-{secrets.token_hex(3)}"
    return _PROCESS_SESSION_ID


# ─── Internal: merge amendments into base records ─────────────────────


#: Fields that have been observed leaking into decision bodies as
#: ``<parameter name="X">value`` blocks. Anything not listed is left in the
#: text rather than silently guessed at.
_RECOVERABLE_PARAMS = frozenset(
    {"file_path", "symbol", "context", "tags", "do_not_revert"}
)

_STRANDED_RE = re.compile(
    r'</?(?:decision|parameter)(?:\s+name="(?P<name>[a-z_]+)")?>[ \t]*(?P<value>[^<\n]*)',
    re.IGNORECASE,
)


def _recover_stranded_parameters(text: str) -> tuple[str, dict[str, Any]]:
    """Split a malformed decision body into (clean_text, recovered_fields).

    A decision recorded through a malformed tool call can arrive with its
    other arguments serialized into the body::

        Use bcrypt for passwords.</decision>
        <parameter name="file_path">auth.py</parameter>
        <parameter name="do_not_revert">true

    The decision itself is fine; only the envelope is broken. Rejecting it
    would lose real memory, so we parse the block out, hand the values back
    to the caller, and keep the prose.

    Unknown parameter names are dropped from the returned mapping but their
    text is still removed, so the stored decision stays readable.
    Returns the input unchanged when no marker is present (the common case,
    so this costs one substring check).
    """
    if not text or "<parameter name=" not in text:
        return text, {}

    recovered: dict[str, Any] = {}
    for m in _STRANDED_RE.finditer(text):
        name = (m.group("name") or "").lower()
        value = (m.group("value") or "").strip()
        if not name or name not in _RECOVERABLE_PARAMS or not value:
            continue
        if name == "do_not_revert":
            recovered[name] = value.lower() in ("true", "1", "yes", "on")
        elif name == "tags":
            parts = [t.strip(" \"'[]") for t in value.split(",")]
            cleaned = [t for t in parts if t]
            if cleaned:
                recovered[name] = cleaned
        else:
            recovered[name] = value

    clean = _STRANDED_RE.sub("", text).strip()
    # If stripping consumed everything, keep the original rather than
    # persisting an empty decision.
    return (clean or text), recovered


#: Merged-view cache, keyed by (path, mtime_ns, size) — 4.0 Step 4.
#:
#: ``read_merged`` re-parsed the ENTIRE decision store on every call.
#: Profiled at 178 ``json.loads`` per ``search()``, which put p95 at
#: 10.18 ms against D00012K's 3 ms warm-call ceiling. The store is
#: append-only, so mtime+size is a sound invalidation key: any write
#: changes both. A stale read is therefore impossible, and the cost of a
#: cold miss is exactly what the old path paid every time.
_MERGED_CACHE: dict[str, tuple[tuple[int, int], list[dict[str, Any]]]] = {}


def invalidate_merged_cache() -> None:
    """Drop the merged-view cache. Tests and repair paths that rewrite the
    store in place (rather than appending) should call this."""
    _MERGED_CACHE.clear()


def _read_merged(project_root: Path | None = None) -> list[dict[str, Any]]:
    """Read decisions.jsonl + fold amendment lines into their base records.

    Thin wrapper around the v3.0.1 shared primitive
    ``jsonl_store.read_merged`` so working/skills/activity/reflections
    stores can reuse the SAME amendment-overlay semantics without
    copying the merge dance. Behavior preserved exactly: amendment
    records carry the same ``id`` as the base plus a truthy
    ``_amendment_to_id`` marker; later amendments win; orphan
    amendments emit as their own record for diagnosis.

    Callers get shallow COPIES of the cached records, never the cached
    objects. Handing out the originals made the cache mutable-by-accident:
    ``list_all(full=True)`` passes records straight through, so a single
    ``d["decision"] = ...`` anywhere poisoned the merged view for every
    later reader in the process — verified, ``list_all()[0] is
    list_all()[0]`` was True and an edit survived into the next call. It
    never reaches disk, so it disappears on restart; that is the worst
    shape a bug can take in an enforcement read path. Before the cache,
    ``read_merged`` reparsed each time and mutation was harmless.

    ``dict(r)`` is ~2 orders of magnitude cheaper than the ``json.loads``
    it replaces, so the Step 4 budget win survives intact.
    """
    path = paths.decisions_path(project_root)
    try:
        st = path.stat()
        key = str(path)
        stamp = (st.st_mtime_ns, st.st_size)
        cached = _MERGED_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            return [_view(r) for r in cached[1]]
        merged = jsonl_store.read_merged(path)
        _MERGED_CACHE[key] = (stamp, merged)
        return [_view(r) for r in merged]
    except OSError:
        # Missing/unreadable store — fall through to the uncached read so
        # the caller sees the same empty-or-error behaviour as before.
        return [_view(r) for r in jsonl_store.read_merged(path)]


def _view(record: dict[str, Any]) -> dict[str, Any]:
    """A reader's copy of a stored record, with its path spelled with ``/``.

    Records written on Windows by an older version hold backslashes. They are
    translated here and left as they are on disk.
    """
    copy = dict(record)
    if isinstance(copy.get("file_path"), str):
        copy["file_path"] = to_posix(copy["file_path"])
    return copy


def get(decision_id: str) -> dict[str, Any] | None:
    """Return the merged record for ``decision_id``, or None if not found."""
    for rec in _read_merged():
        if str(rec.get("id")) == decision_id:
            return rec
    return None


#: Below this many characters a text matching only the START of a decision is
#: too weak a signal to call it the same decision.
_RESTATEMENT_MIN_PREFIX = 30

_SUPERSEDES_PREFIX_RE = re.compile(r"^\[supersedes [^\]]*\]\s*", re.IGNORECASE)


def _restatement_key(text: str) -> str:
    """Case-, spacing- and end-punctuation-insensitive form of a decision."""
    text = _SUPERSEDES_PREFIX_RE.sub("", text.strip())
    return " ".join(text.lower().split()).rstrip(" .!;:")


def find_restatement(text: str, file_path: str | None = None) -> str | None:
    """Return the id of the active decision that ``text`` merely repeats.

    Used by ``write_session_log``: agents record a decision, then repeat it in
    the log. Deliberately NARROWER than ``check_conflict``, whose token-set
    similarity calls "timeout is 30" and "timeout is 60" duplicates. A missed
    match costs a visible twin; a false one hides a decision, so only these
    count as a repeat:

    - the same text, ignoring case, spacing and end punctuation;
    - its opening, cut with an explicit ellipsis;
    - its complete first sentence, unless the rest negates it.

    Decisions about two different files are never the same decision, and
    superseded or outdated ones are never matched.
    """
    truncated = text.rstrip().endswith(("…", "..."))
    key = _restatement_key(text.rstrip().rstrip("…").rstrip("."))
    if not key:
        return None

    if file_path:
        file_path = to_posix(file_path)
    for rec in reversed(_read_merged()):
        if rec.get("is_superseded") or rec.get("superseded_by"):
            continue
        if rec.get("is_outdated"):
            continue
        other_path = rec.get("file_path")
        if file_path and other_path and file_path != other_path:
            continue
        other = _restatement_key(str(rec.get("decision") or ""))
        if key == other:
            return str(rec.get("id"))
        if len(key) < _RESTATEMENT_MIN_PREFIX or not other.startswith(key):
            continue
        if truncated:
            return str(rec.get("id"))
        rest = other[len(key) :]
        if rest[:2] in (". ", "! ", "; ") and not reconcile.negation_disagrees(
            reconcile._tokenize(key), reconcile._tokenize(other)
        ):
            return str(rec.get("id"))
    return None


# ─── Writes ──────────────────────────────────────────────────────────


def record(
    decision: str,
    *,
    file_path: str | None = None,
    symbol: str | None = None,
    context: str | None = None,
    do_not_revert: bool = False,
    session_id: str | None = None,
    tags: list[str] | None = None,
    alternatives_considered: list[str] | None = None,
    would_re_examine_if: str | None = None,
) -> str:
    """Append one decision; return the generated ID.

    v3.1.x adds counter-decision discipline:

    - ``alternatives_considered`` (list[str]): the strongest alternatives
      we rejected. Surfaces the *losers* of the decision so future
      sessions can see what was considered and weigh whether to revisit.
      Empty list / None is allowed (legacy decisions, trivial choices).
    - ``would_re_examine_if`` (str): the condition that should trigger
      a re-examination of this decision. Especially valuable when paired
      with ``do_not_revert`` — turns the one-way ratchet into an active
      precondition. Example: "if PyPI package size exceeds 5 MB" or
      "if a user reports a leaked secret in a committed memory file".

    Side effects: incrementally updates manifest.yaml + FTS5 cache.
    """
    paths.ensure_dirs()

    # 4.0 Step 3.4: recover fields the caller serialized INTO the decision
    # body instead of passing as arguments. D000014 diagnosed this in May
    # 2026 and it was never systematically fixed; measured across all
    # registered projects, 262 of 1269 base decisions (21%) carry a leaked
    # `<parameter name="...">` block — 164 lost their context, 99 lost
    # file_path, and 14 were INTENDED do_not_revert with the lock never
    # landing. Recovering beats rejecting: the decision is real, only its
    # envelope was malformed.
    decision, _rec = _recover_stranded_parameters(decision)
    if _rec:
        file_path = file_path or _rec.get("file_path")
        symbol = symbol or _rec.get("symbol")
        context = context or _rec.get("context")
        if not tags and _rec.get("tags"):
            tags = _rec["tags"]
        if not do_not_revert and _rec.get("do_not_revert"):
            do_not_revert = True
        logger.warning(
            "decisions_store.record: recovered %s from a malformed decision "
            "body (fields serialized into the text instead of passed as "
            "arguments)",
            sorted(_rec),
        )

    if file_path:
        file_path = to_posix(file_path)

    # Normalize tags: lowercase, strip whitespace, dedup, sort
    # (lowercase normalization is the same rule manifest.incremental_add
    # applies; doing it here keeps the on-disk record clean too).
    # Tags reach AGENTS.md and the committed log like the text does: scrub them.
    norm_tags = sorted(
        {
            sanitize.scrub_sensitive(str(t).strip().lower())
            for t in (tags or [])
            if str(t).strip()
        }
    )

    # v3.1.x: scrub api-key / Bearer / password / AWS AKIA / long hex /
    # long base64 BEFORE persisting. A user prompt or stack trace pasted
    # into a decision text/context could otherwise commit a secret into
    # decisions.jsonl, the FTS5 index, the digest, and AGENTS.md.
    sanitized_decision = sanitize.scrub_sensitive(decision.strip())
    sanitized_context = sanitize.scrub_sensitive(context) if context else context

    # v3.1.x: alternatives are sanitized too (a "rejected option" string
    # can carry a secret just like the chosen decision can).
    sanitized_alternatives = [
        sanitize.scrub_sensitive(str(a).strip())
        for a in (alternatives_considered or [])
        if str(a).strip()
    ]
    sanitized_re_examine = (
        sanitize.scrub_sensitive(would_re_examine_if.strip())
        if would_re_examine_if and would_re_examine_if.strip()
        else None
    )

    # v3.6.0: optional symbol scope for region-level decision locking. A bare
    # identifier (function / class name) — strip + cap; None when blank. Not a
    # free-text field, so no secret-scrub needed, but bound the length so a
    # malformed value can't bloat the record / AGENTS.md.
    norm_symbol = symbol.strip()[:200] if symbol and symbol.strip() else None

    # 4.0 Step 7: DERIVE the symbol when the caller didn't name one.
    #
    # `symbol` has existed since v3.6.0 and is what makes region-level
    # locking possible — decision_lock then blocks only edits INSIDE the
    # named function instead of anywhere in the file. It sits at 1/123
    # populated, because setting it requires an agent to type it. Every
    # field a MACHINE writes is populated (outcome 21%, origin 68%); every
    # field an AGENT must type is not. So derive it from the session's own
    # edits rather than asking harder.
    #
    # Best-effort and conservative: an unresolved anchor leaves symbol
    # None and the decision stays file-scoped, exactly as today. A WRONG
    # symbol is worse than none — it would scope a lock to a region the
    # decision has nothing to do with — so anchor.py returns None on any
    # ambiguity rather than guessing.
    if norm_symbol is None and file_path:
        try:
            from mcp_server.storage import anchor as _anchor

            _sid = session_id or default_session_id(project_root=None)
            _derived = _anchor.symbol_for_session_edit(str(file_path), _sid)
            if _derived:
                norm_symbol = _derived[:200]
                logger.debug(
                    "decisions_store.record: derived symbol %r for %s",
                    norm_symbol,
                    file_path,
                )
        except Exception as exc:  # noqa: BLE001 — never fail a write on this
            logger.debug("decisions_store.record: symbol derivation failed: %s", exc)

    base_record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session_id": session_id or default_session_id(),
        "file_path": file_path,
        "symbol": norm_symbol,
        "decision": sanitized_decision,
        "context": sanitized_context,
        "do_not_revert": bool(do_not_revert),
        "tags": norm_tags,
        "supersedes": None,
        "superseded_by": None,
        "outcome": None,
        # v3.1.x: counter-decision discipline. Surfaces the rejected
        # alternatives + the trigger that should force a re-examination.
        # Empty/None tolerated on read (legacy v3.0.x records).
        "alternatives_considered": sanitized_alternatives,
        "would_re_examine_if": sanitized_re_examine,
        # v3.1.0 M1: provenance tagging. Optional in reads (v3.0.x
        # records have no origin; readers treat as ide="unknown").
        "origin": origin.current_origin(),
    }

    # Content identity, computed BEFORE the id exists — which is the point:
    # `id` is minted per-store and rewritten by id_repair, `uid` is the same
    # value on every machine that holds this decision (Step 9 · S2).
    base_record["uid"] = uid_mod.compute(base_record)

    decision_id = jsonl_store.append_with_generated_id(
        paths.decisions_path(), base_record
    )
    base_record["id"] = decision_id

    # Best-effort manifest + FTS5 + digest update (P9: never fail the write).
    try:
        manifest.incremental_add(paths.manifest_path(), base_record)
    except Exception as exc:  # noqa: BLE001
        logger.warning("decisions_store.record: manifest update failed: %s", exc)

    try:
        fts5_index.add_decision(paths.fts5_path(), base_record)
    except Exception as exc:  # noqa: BLE001
        # The decision is already durable in the JSONL, so per P9 we do not
        # fail the write. But the index is now missing a row it should have,
        # and staleness_check's 1-second epsilon can still call it fresh --
        # leaving this decision unsearchable until some later write happens
        # to clear the epsilon. Flag the index so the next search rebuilds.
        logger.warning(
            "decisions_store.record: FTS5 update failed (%s); flagging the "
            "index stale so the next search rebuilds it",
            exc,
        )
        fts5_index.mark_stale(paths.fts5_path())

    try:
        # Incrementally append one digest entry so RelevanceInject can
        # surface the summary without waiting for `codevira sync`.
        digest_rec = digest.digest_record(base_record)
        jsonl_store.append(paths.digest_path(), digest_rec)
    except Exception as exc:  # noqa: BLE001
        logger.warning("decisions_store.record: digest update failed: %s", exc)

    # v3.1.0 M4: a decision tied to a file is a high-signal "attention"
    # event. Mirror it into the activity log so the capture pipeline sees
    # the file. Best-effort (P9 — the decision is already persisted).
    _activity_origin = base_record["origin"]
    _activity_session = base_record["session_id"]
    if file_path:
        try:
            from mcp_server.storage import activity_store

            activity_store.add(
                str(file_path),
                kind=activity_store.KIND_DECISION_REF,
                session_id=str(_activity_session) if _activity_session else None,
                origin_override=_activity_origin
                if isinstance(_activity_origin, dict)
                else None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("decisions_store.record: activity add failed: %s", exc)

    # Phase D — regenerate AGENTS.md so other AI tools (Copilot, Codex,
    # Cursor, Gemini, Factory, Amp, Zed, RooCode, Jules) see
    # the new decision on their next prompt. Best-effort (P9).
    _sync_agents_md_best_effort()

    return decision_id


def record_many(
    records: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Append many decisions. Returns ``(ids, errors)``.

    Each input record may have: decision (required), file_path, context,
    do_not_revert, session_id, tags. Bad records (missing decision) are
    skipped + reported in errors; the others still get written.
    """
    paths.ensure_dirs()

    ids: list[str] = []
    errors: list[dict[str, Any]] = []
    valid_records: list[dict[str, Any]] = []

    for i, r in enumerate(records):
        text = r.get("decision")
        if not text or not isinstance(text, str):
            errors.append({"index": i, "error": "decision must be a non-empty string"})
            continue

        norm_tags = sorted(
            {
                sanitize.scrub_sensitive(str(t).strip().lower())
                for t in (r.get("tags") or [])
                if str(t).strip()
            }
        )
        # v3.7.1: scrub secrets, exactly as record() does. This path skipped
        # sanitization entirely, so an API key pasted into a bulk-imported
        # decision was written verbatim to decisions.jsonl, the FTS5 index, the
        # digest AND AGENTS.md — a file that is COMMITTED to the repo. A
        # credential could therefore reach git through the memory layer.
        _context = r.get("context")
        valid_records.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "session_id": r.get("session_id") or default_session_id(),
                "file_path": to_posix(r["file_path"])
                if isinstance(r.get("file_path"), str)
                else r.get("file_path"),
                "decision": sanitize.scrub_sensitive(text.strip()),
                "context": sanitize.scrub_sensitive(_context) if _context else _context,
                "do_not_revert": bool(r.get("do_not_revert", False)),
                "tags": norm_tags,
                "supersedes": None,
                "superseded_by": None,
                "outcome": None,
                # v3.1.0 M1: provenance tagging (see record() above).
                "origin": origin.current_origin(),
            }
        )

    # Use individual append_with_generated_id calls so each gets an ID
    # (append_many doesn't auto-assign IDs).
    for rec in valid_records:
        did = jsonl_store.append_with_generated_id(paths.decisions_path(), rec)
        rec["id"] = did
        ids.append(did)
        try:
            manifest.incremental_add(paths.manifest_path(), rec)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "decisions_store.record_many: manifest update failed for %s: %s",
                did,
                exc,
            )
        try:
            fts5_index.add_decision(paths.fts5_path(), rec)
        except Exception as exc:  # noqa: BLE001
            # Same contract as record(): never fail the write, but make sure
            # the missing row cannot hide behind the staleness epsilon.
            logger.warning(
                "decisions_store.record_many: FTS5 update failed for %s (%s); "
                "flagging the index stale so the next search rebuilds it",
                did,
                exc,
            )
            fts5_index.mark_stale(paths.fts5_path())
        try:
            digest_rec = digest.digest_record(rec)
            jsonl_store.append(paths.digest_path(), digest_rec)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "decisions_store.record_many: digest update failed for %s: %s",
                did,
                exc,
            )

    # Phase D — single AGENTS.md regen for the whole batch (cheap; ~10ms).
    if ids:
        _sync_agents_md_best_effort()

    return ids, errors


# ─── Reads ───────────────────────────────────────────────────────────


def list_all(
    *,
    limit: int = 20,
    since: str | None = None,
    file_pattern: str | None = None,
    protected_only: bool = False,
    session_id: str | None = None,
    tags: list[str] | None = None,
    include_superseded: bool = False,
    include_outdated: bool = False,
    full: bool = False,
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Filter + paginate decisions. Filters are AND-combined.

    ``tags`` filter is intersection: a decision matches only if it has
    ALL the requested tags.

    ``include_outdated`` (v3.7.0): outdated-tombstoned decisions
    (``mark_outdated``) are hidden by default so stale memory stops
    surfacing; pass True to include them.

    ``project_root`` (4.0): read THAT project's store rather than
    resolving one ambiently from cwd/env. The enforcement path must pass
    it — a policy evaluating project A's edit against project B's locked
    decisions is the cross-project bleed shape of D00011U/D00011V, and it
    was reachable here because ``SignalContext`` carried a project_root
    that this function ignored. ``None`` preserves the previous ambient
    behaviour for every other caller.
    """
    merged = _read_merged(project_root)
    filtered: list[dict[str, Any]] = []
    if file_pattern:
        file_pattern = to_posix(file_pattern)

    norm_tags_filter = (
        {str(t).strip().lower() for t in tags if str(t).strip()} if tags else None
    )

    for d in merged:
        if not include_superseded and (
            d.get("is_superseded") or d.get("superseded_by")
        ):
            continue
        if not include_outdated and d.get("is_outdated"):
            continue
        if protected_only and not d.get("do_not_revert"):
            continue
        if session_id is not None and d.get("session_id") != session_id:
            continue
        if since and (d.get("ts") or "") < since:
            continue
        if file_pattern:
            fp = d.get("file_path") or ""
            # Exact match FIRST, then glob. v3.7.1: this used to be fnmatch
            # alone, which silently treats the caller's LITERAL path as a
            # pattern. Any path containing fnmatch metacharacters ([ ] * ?)
            # therefore failed to match itself — so a decision recorded against
            # `app/[slug]/page.tsx` was invisible to list_decisions AND its
            # do_not_revert lock never fired, because decision_lock passes the
            # concrete target path here. That is every dynamic route in
            # Next.js / SvelteKit / Remix: memory silently missing and
            # protection silently off, with no error either way.
            # Exact-first is additive — existing glob callers are unaffected.
            if fp != file_pattern and not fnmatch.fnmatch(fp, file_pattern):
                continue
        if norm_tags_filter is not None:
            d_tags = {str(t).lower() for t in (d.get("tags") or [])}
            if not norm_tags_filter.issubset(d_tags):
                continue
        filtered.append(d)

    # Most recent first
    filtered.sort(key=lambda d: d.get("ts") or "", reverse=True)
    total = len(filtered)
    paged = filtered[:limit]

    if full:
        decisions = [{**d, **_dnr_fields(d)} for d in paged]
    else:
        # Slim shape — preserve the v2.1.2 contract: id, decision, file_path,
        # do_not_revert, tags, created_at.
        decisions = [
            {
                "id": d.get("id"),
                "decision": _truncate(d.get("decision") or "", 200),
                "file_path": d.get("file_path"),
                "do_not_revert": bool(d.get("do_not_revert", False)),
                "tags": d.get("tags") or [],
                "created_at": d.get("ts"),
                "session_id": d.get("session_id"),
                # v3.7.0: expose outcome so freshness-ranking callers
                # (get_session_context) can down-rank reverted decisions.
                "outcome": d.get("outcome"),
                # 4.0.1: {dnr_soft_expired, dnr_age_days} on locked decisions.
                **_dnr_fields(d),
            }
            for d in paged
        ]

    return {
        "count": len(paged),
        "total": total,
        "has_more": total > limit,
        "decisions": decisions,
    }


def _dnr_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Soft-expire status for a projection, or ``{}`` when there is no lock.

    v3.2.0 shipped :func:`compute_dnr_soft_expire` and documented the result
    as surfaced on search / list output, but nothing ever called it — a
    decision locked three years ago read exactly like one locked this morning.
    This is the wiring.

    Emitted ONLY for ``do_not_revert`` decisions. ``soft_expired`` is
    definitionally False without a lock to expire, so carrying the pair on
    every row would be pure token cost on a surface that is deliberately
    summary-by-default. Absent keys therefore mean "not protected", never
    "not computed".
    """
    if not record.get("do_not_revert"):
        return {}
    status = compute_dnr_soft_expire(record)
    return {
        "dnr_soft_expired": bool(status["soft_expired"]),
        "dnr_age_days": status["age_days"],
    }


def search(
    query: str,
    *,
    limit: int = 5,
    since: str | None = None,
    project_root: Path | None = None,
) -> list[dict[str, Any]]:
    """BM25 search via FTS5; returns digest records ranked by relevance.

    ``since`` filter is post-applied (cheap; small result set).

    ``project_root`` (v3.6.0) selects which project to search. ``None`` (the
    default) targets the current project — behavior is byte-for-byte unchanged.
    A non-None root searches THAT project's ``.codevira/`` store instead, which
    is how ``search_all_projects`` reuses this function per registered project.
    """
    if not query or not query.strip():
        return []

    decisions_p = paths.decisions_path(project_root)
    fts5_p = paths.fts5_path(project_root)

    # Lazy rebuild if stale.
    if fts5_index.staleness_check(decisions_p, fts5_p):
        try:
            fts5_index.rebuild_from_jsonl(decisions_p, fts5_p)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "decisions_store.search: FTS5 rebuild failed: %s",
                exc,
            )

    hits = fts5_index.search(fts5_p, query, limit=limit * 2)
    if not hits:
        return []

    # Load merged decisions; map by id for quick lookup.
    # 4.0 Step 4: go through the mtime-keyed cache rather than re-parsing
    # the whole store per search (178 json.loads/search before this).
    merged = _read_merged(project_root)
    by_id = {str(d.get("id")): d for d in merged}

    # v4.1 (Phase 26): ONE instant for the whole comparison. Sampling the clock
    # per row makes rows evaluated later score microseconds younger, i.e. the
    # order becomes a function of evaluation order. That bug shipped once.
    _now = datetime.now(timezone.utc)

    results: list[dict[str, Any]] = []
    for hit_rank, hit in enumerate(hits):
        d = by_id.get(hit["decision_id"])
        if d is None:
            continue
        # Skip superseded (defensive — FTS5 already excludes them on
        # rebuild, but if cache is stale we re-filter).
        if d.get("is_superseded") or d.get("superseded_by"):
            continue
        # Skip outdated tombstones (v3.7.0) so stale memory stops surfacing.
        if d.get("is_outdated"):
            continue
        if since and (d.get("ts") or "") < since:
            continue
        result_dnr = _dnr_fields(d)
        result = {
            "id": d.get("id"),
            "decision": d.get("decision"),
            # 4.0 Step 2.3: `context` holds the reasoning on ~81% of
            # decisions and was dropped here, so even full=True returned a
            # decision with no "why". The evidence existed and never reached
            # a reader.
            "context": d.get("context"),
            "alternatives_considered": d.get("alternatives_considered"),
            "would_re_examine_if": d.get("would_re_examine_if"),
            "file_path": d.get("file_path"),
            "do_not_revert": bool(d.get("do_not_revert", False)),
            "tags": d.get("tags") or [],
            "created_at": d.get("ts"),
            "score": hit["score"],
            # 4.0 Step 6: say WHY this surfaced. `score` alone is a raw
            # FTS5 BM25 figure — unbounded, negative, and meaningless to a
            # reader. skills_store.search has emitted a breakdown since
            # v3.1.0; decision search never did, so the one surface agents
            # actually use was the one that could not be debugged. Bounded
            # rank_norm is included because raw BM25 cannot be compared
            # across queries.
            "score_breakdown": {
                "bm25": hit["score"],
                "rank": hit_rank,
                "rank_norm": retrieval_score.rank_norm(hit_rank, len(hits)),
                # v4.1 (Phase 26): outcome-confidence x recency. Reported, not
                # just applied — `score` stays raw BM25 so the field's meaning
                # is unchanged for callers, and this says why the ORDER moved.
                "freshness": retrieval_score.freshness(
                    d.get("outcome"),
                    d.get("ts"),
                    now=_now,
                    dnr_soft_expired=bool(result_dnr.get("dnr_soft_expired")),
                ),
                "matched": "fts5",
            },
            "snippet": hit.get("snippet"),
            # v3.7.0: expose outcome for freshness-ranking (reverted down-rank).
            "outcome": d.get("outcome"),
            # v3.1.0 M1: pass origin through so check_conflict can
            # surface provenance per candidate. None for v3.0.x records
            # (callers treat absent → ide="unknown").
            "origin": d.get("origin"),
            # 4.0.1: {dnr_soft_expired, dnr_age_days} on locked decisions.
            **result_dnr,
        }
        results.append(result)

    # v4.1 (Phase 26): re-rank BM25 relevance by freshness, THEN cap.
    #
    # The cap used to sit inside the loop above, so the surviving set was the
    # first `limit` in pure BM25 order and freshness could only reorder what
    # relevance had already chosen — a decision reverted-past or two years old
    # still displaced a current one. `hits` is fetched at limit*2 precisely to
    # leave this headroom, and the filters above (superseded / outdated /
    # since) already thin the set, so ranking the survivors costs nothing.
    #
    # rank_norm, not raw BM25: BM25 is unbounded and negative, so multiplying
    # it by a [0,1] factor would flip sign and invert the ordering. id is the
    # final tiebreak so equal scores cannot be ordered by arrival.
    results.sort(
        key=lambda r: (
            -(r["score_breakdown"]["rank_norm"] * r["score_breakdown"]["freshness"]),
            str(r.get("id") or ""),
        )
    )
    return results[:limit]


#: Cap on how many projects a single cross-project search will touch. Each
#: project is a SQLite open + (possibly) an FTS rebuild + a search, run
#: sequentially, so an unbounded fan-out over a machine with hundreds of
#: registered repos would be slow. Bounds latency; logged when it bites.
_MAX_CROSS_PROJECTS = 50


def search_all_projects(
    query: str, *, limit: int = 5, since: str | None = None
) -> list[dict[str, Any]]:
    """Cross-project decision search (v3.6.0): BM25 search every registered
    project's ``.codevira/`` decision store and return the top matches, each
    tagged with the project it came from.

    Reuses ``search`` per project (so per-project ranking, staleness rebuild,
    and superseded filtering are identical to single-project search). Skipped:
    projects whose decision file is gone (moved / ghost / never recorded) and
    invalid roots ($HOME / system dirs). One project erroring out never sinks
    the whole search; at most ``_MAX_CROSS_PROJECTS`` projects are touched.

    Each returned row is the normal ``search`` row plus:
      * ``project``      — the project's name (falls back to its dir name)
      * ``project_path`` — the resolved project root on disk

    **Merge ranking.** BM25 ``score`` is a per-index distance — it is NOT
    comparable across projects (it depends on each corpus's term/length
    statistics), so we do NOT sort the union by raw score (that would let a
    weak match in a term-rare repo outrank a strong one elsewhere). Instead we
    interleave by per-project RANK: every project's #1 first (ties broken by
    raw score), then every #2, and so on. This is corpus-independent and gives
    each project — including the current one — fair representation in the top-N.
    The raw ``score`` is still returned for reference.
    """
    if not query or not query.strip():
        return []
    try:
        from mcp_server._project_inventory import enumerate_projects
        from mcp_server.paths import get_project_root, is_invalid_project_root
    except Exception:  # noqa: BLE001 — inventory unavailable → no cross-project
        return []

    def _resolve_key(root: Path) -> str:
        """Canonical dedup key. ``get_project_root`` always returns a
        ``.resolve()``-d path, but a registered ``canonical_path`` may be the
        raw string stored at registration (e.g. an unresolved ``/var`` symlink
        on macOS). Resolve both so the same dir can't be searched twice."""
        try:
            return str(root.resolve())
        except OSError:
            return str(root)

    seen_roots: set[str] = set()
    merged_hits: list[dict[str, Any]] = []

    def _search_one(root: Path, name: str | None) -> None:
        if len(seen_roots) >= _MAX_CROSS_PROJECTS:
            return
        key = _resolve_key(root)
        if key in seen_roots:
            return  # a project can surface via the slug dir, db row, AND cwd
        seen_roots.add(key)
        if is_invalid_project_root(root):
            return  # $HOME / system dir / otherwise unsafe root — never search
        resolved = Path(key)
        if not paths.decisions_path(resolved).is_file():
            return  # ghost / moved / never recorded a decision here
        try:
            hits = search(query, limit=limit, since=since, project_root=resolved)
        except Exception:  # noqa: BLE001 — isolate a bad project's failure
            return
        proj_name = name or resolved.name
        for rank, h in enumerate(hits):
            merged_hits.append(
                {**h, "project": proj_name, "project_path": key, "_rank": rank}
            )

    enumerated = 0
    for entry in enumerate_projects():
        root_str = entry.canonical_path
        if not root_str:
            continue  # slug-only entry with no resolvable on-disk path
        _search_one(Path(root_str), entry.name)
        enumerated += 1
        if enumerated >= _MAX_CROSS_PROJECTS:
            logger.warning(
                "search_all_projects: capped at %d projects; some not searched",
                _MAX_CROSS_PROJECTS,
            )
            break

    # Always include the CURRENT project, even if it isn't registered yet
    # (used only via CLI, or just initialised). No-op (dedup) if already seen.
    try:
        _search_one(get_project_root(), None)
    except Exception:  # noqa: BLE001 — cwd not a project / unresolvable → skip
        pass

    # Interleave by per-project rank (corpus-independent); raw score only
    # tie-breaks within the same rank. Strip the internal _rank before return.
    merged_hits.sort(key=lambda r: (r.get("_rank", 0), r.get("score", 0.0)))
    out = merged_hits[:limit]
    for r in out:
        r.pop("_rank", None)
    return out


def list_tags_with_counts() -> dict[str, Any]:
    """Read manifest.yaml; return tags sorted by count desc, name asc."""
    m = manifest.load(paths.manifest_path())
    tags_with_counts = [
        {"tag": t, "count": len(ids)} for t, ids in m.get("tags", {}).items()
    ]
    tags_with_counts.sort(key=lambda x: (-x["count"], x["tag"]))
    return {"tags": tags_with_counts, "total_unique": len(tags_with_counts)}


# ─── Mutations (append-as-amendment) ────────────────────────────────


def _base_uid(decision_id: str) -> str:
    """The uid of ``decision_id``'s RAW base line, or ``""``.

    Deliberately not ``uid_of(get(decision_id))``. ``get`` returns the
    AMENDMENT-MERGED view, and for a pre-4.0 record — which has no stored
    uid, so the uid is derived from content — the merged view hashes the
    base's fields PLUS every field folded in from earlier amendments.
    ``id_repair`` hashes the raw base line. The two therefore disagree the
    moment a decision has one amendment, and the S3b exact-match edge
    silently falls back to the ``(old_id, writer)`` heuristic it exists to
    replace. Reproduced on a base with one amendment: 4aceb79e64579eac
    (raw) vs a1a5090cabe3c8ab (merged).

    Every one of the ~1,365 decisions in the reference corpus is pre-4.0
    and uid-less, so this was the whole existing store — and the records
    with the most amendments, the ones a two-host merge most needs to
    attribute correctly, were exactly the ones it failed for.

    A 4.0-written base carries a stored ``uid`` that ``read_merged`` never
    overlays (``_AMENDMENT_NEVER_OVERLAYS``), so both routes already agreed
    for those; this makes the derived case agree too.
    """
    path = paths.decisions_path()
    try:
        for rec in jsonl_store.read_all(path):
            if str(rec.get("id")) != str(decision_id):
                continue
            if rec.get("_amendment_to_id"):
                continue  # an amendment, not the base
            return uid_mod.uid_of(rec)
    except OSError:
        pass
    return ""


def _amendment(
    decision_id: str, *, ts: str | None = None, **fields: Any
) -> dict[str, Any]:
    """Build an amendment row, carrying the provenance of whoever made it.

    4.0 Step 9. Amendments used to omit ``origin`` entirely — 0 of 96 in
    the reference store — which left every one of them unattributable.
    That is what breaks a two-host merge: ``id_repair`` renumbers a
    colliding base and needs ``(old_id, writer)`` to decide which copy an
    amendment belongs to. With no writer it cannot, so the amendment
    stays on whoever won the id race. A supersession then marks the wrong
    engineer's decision retired while the real one still reads current.

    Ordering matters here and is not incidental: this could only land
    AFTER ``device_id`` (S1). Stamping a writer that drifts every few
    weeks would have made the same case resolve to the WRONG loser with
    no flag, which is worse than not resolving it at all.

    The base's own ``origin`` is safe — ``jsonl_store`` refuses to
    overlay it (``_AMENDMENT_NEVER_OVERLAYS``), so amending someone
    else's decision does not rewrite its authorship to you.
    """
    row = {
        "id": decision_id,
        "ts": ts or datetime.now(timezone.utc).isoformat(),
        "_amendment_to_id": decision_id,
        "origin": origin.current_origin(),
        **fields,
    }

    # Step 9 · S3b: name the base by CONTENT, not by id. `_amendment_to_id`
    # is ambiguous the moment two machines mint the same id — which is the
    # whole reason id_repair has to guess at all. A uid names exactly one
    # record, so an amendment carrying one needs no guessing.
    #
    # Best-effort: a base with no resolvable uid leaves the edge unset and
    # the (old_id, writer) path handles it exactly as before.
    try:
        base_uid = _base_uid(decision_id)
        if base_uid:
            row["_amendment_to_uid"] = base_uid
    except Exception as exc:  # noqa: BLE001 — never fail a mutation over this
        logger.debug("decisions_store._amendment: uid edge skipped: %s", exc)

    row["uid"] = uid_mod.compute(row)
    return row


def mark_protected(decision_id: str) -> dict[str, Any]:
    """Flip do_not_revert=True via an amendment line."""
    paths.ensure_dirs()
    if get(decision_id) is None:
        return {"success": False, "error": f"decision {decision_id} not found"}

    amendment = _amendment(decision_id, do_not_revert=True)
    jsonl_store.append(paths.decisions_path(), amendment)
    rebuild_indexes()
    return {"success": True, "decision_id": decision_id, "do_not_revert": True}


def reaffirm(decision_id: str) -> dict[str, Any]:
    """v3.2.0: refresh a ``do_not_revert`` decision's soft-expire clock.

    Appends an amendment with ``reaffirmed_at: <now>``. Consumers (and
    :func:`compute_dnr_soft_expire`) treat this as the new effective
    age of the lock — so callers can keep a long-standing decision
    "live" without rewriting it.

    No-op semantics: the function always appends an amendment, even if
    the decision has been reaffirmed recently. Callers wanting "only if
    expired" semantics check :func:`compute_dnr_soft_expire` first.

    Returns ``{success, decision_id, reaffirmed_at}`` on success;
    ``{success: False, error}`` if the decision doesn't exist.
    """
    paths.ensure_dirs()
    if get(decision_id) is None:
        return {"success": False, "error": f"decision {decision_id} not found"}

    now_iso = datetime.now(timezone.utc).isoformat()
    amendment = _amendment(decision_id, ts=now_iso, reaffirmed_at=now_iso)
    jsonl_store.append(paths.decisions_path(), amendment)
    rebuild_indexes()
    return {
        "success": True,
        "decision_id": decision_id,
        "reaffirmed_at": now_iso,
    }


# v3.2.0: do_not_revert soft-expire.
#
# Long-lived `do_not_revert` decisions can grow stale — the world that
# made them right may have changed. v3.2.0 introduces a SOFT expiry: a
# decision still loads as locked, and `compute_dnr_soft_expire()` below
# returns {soft_expired, age_days, max_age_days, effective_ts}.
#
# Since 4.0.1 `_dnr_fields()` projects that onto `search` and `list_all`
# as {dnr_soft_expired, dnr_age_days}, for protected decisions only — an
# unprotected one has no lock to expire, so both keys are omitted rather
# than emitted as False on every row. The lock itself does NOT auto-flip;
# the user (or a future engine policy) decides what to do.
#
# Default threshold: 180 days (~6 months). Override per process via
# CODEVIRA_DNR_SOFT_EXPIRE_DAYS. Set to 0 to disable (always live).

_DEFAULT_DNR_SOFT_EXPIRE_DAYS = 180


def _parse_iso_to_dt(ts: str | None) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _dnr_effective_dt(decision: dict[str, Any]) -> datetime | None:
    """The reference time for measuring a do_not_revert decision's age.

    Picks the LATEST of ``reaffirmed_at`` and ``ts`` (the original write).
    Returns None when neither is parseable.
    """
    candidates = [
        _parse_iso_to_dt(decision.get("reaffirmed_at")),
        _parse_iso_to_dt(decision.get("ts")),
    ]
    valid = [d for d in candidates if d is not None]
    if not valid:
        return None
    return max(valid)


def dnr_soft_expire_days() -> int:
    """Active threshold (in days). Reads CODEVIRA_DNR_SOFT_EXPIRE_DAYS env
    var; falls back to the default. 0 means disabled."""
    import os

    raw = os.environ.get("CODEVIRA_DNR_SOFT_EXPIRE_DAYS")
    if raw is None or not raw.strip():
        return _DEFAULT_DNR_SOFT_EXPIRE_DAYS
    try:
        v = int(raw.strip())
        return v if v >= 0 else _DEFAULT_DNR_SOFT_EXPIRE_DAYS
    except ValueError:
        return _DEFAULT_DNR_SOFT_EXPIRE_DAYS


def compute_dnr_soft_expire(
    decision: dict[str, Any],
    *,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Compute soft-expire status for one merged decision dict.

    Returns ``{soft_expired, age_days, max_age_days, effective_ts}``.

    - ``soft_expired`` is True iff the decision is protected
      (``do_not_revert``) AND the effective age (max of ``reaffirmed_at``
      and original ``ts``) exceeds ``max_age_days``.
    - When the threshold is 0 (disabled), ``soft_expired`` is always
      False — but ``age_days`` is still computed for observability.
    - A non-protected decision has ``soft_expired=False`` regardless of
      age (no lock to expire).
    """
    threshold = max_age_days if max_age_days is not None else dnr_soft_expire_days()
    eff = _dnr_effective_dt(decision)
    if eff is None:
        return {
            "soft_expired": False,
            "age_days": None,
            "max_age_days": threshold,
            "effective_ts": None,
        }
    now = datetime.now(timezone.utc)
    age_days = max(0, int((now - eff).total_seconds() // 86400))
    is_protected = bool(decision.get("do_not_revert"))
    soft_expired = bool(is_protected and threshold > 0 and age_days > threshold)
    return {
        "soft_expired": soft_expired,
        "age_days": age_days,
        "max_age_days": threshold,
        "effective_ts": eff.isoformat(),
    }


def mark_outdated(
    decision_id: str, *, reason: str | None = None, force: bool = False
) -> dict[str, Any]:
    """Tombstone a decision as *outdated* so it stops surfacing in
    ``list_all`` / ``search`` / ``get_session_context`` — WITHOUT deleting it.

    v3.7.0 staleness read-side. Unlike ``supersede`` there is no
    replacement decision; use this when a decision is simply no longer true
    and has no successor. Reversible: writes an amendment (audit preserved),
    cleared via ``set_flag(is_outdated=False)``.

    A ``do_not_revert`` (protected) decision is NOT retired without
    ``force=True`` — otherwise this would be a silent back door around the
    protection contract (any AI, any IDE, one call, and the decision vanishes
    from every reader). Refusal returns ``{success: False, do_not_revert:
    True}``; the caller should surface the reasoning and pass ``force=True`` or
    use ``supersede_decision`` instead.
    """
    paths.ensure_dirs()
    existing = get(decision_id)
    if existing is None:
        return {"success": False, "error": f"decision {decision_id} not found"}
    if existing.get("do_not_revert") and not force:
        return {
            "success": False,
            "error": (
                f"decision {decision_id} is do_not_revert (protected). Surface "
                f"its reasoning and pass force=True to retire it, or use "
                f"supersede_decision to replace it."
            ),
            "do_not_revert": True,
        }
    now = datetime.now(timezone.utc).isoformat()
    amendment = _amendment(
        decision_id,
        ts=now,
        is_outdated=True,
        outdated_at=now,
        outdated_reason=(reason.strip()[:500] if reason and reason.strip() else None),
    )
    jsonl_store.append(paths.decisions_path(), amendment)
    rebuild_indexes()
    return {"success": True, "decision_id": decision_id, "is_outdated": True}


def set_flag(
    decision_id: str,
    *,
    do_not_revert: bool | None = None,
    tags: list[str] | None = None,
    is_outdated: bool | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Lightweight in-place flag/tag updates via an amendment line.

    v3.0 RC-audit follow-up: ``supersede`` is the only general-purpose
    way to change a decision in v2.2/v3.0, but it requires you to
    rewrite the full decision text and a reason — overkill for flipping
    ``do_not_revert`` from True → False or correcting a tag typo.
    ``set_flag`` writes a single amendment record that the read path
    (``_read_merged``) merges into the canonical view.

    Returns ``{success, decision_id, updates}`` where ``updates`` is the
    dict of fields actually changed. No-op (returns ``updates={}``) if
    the caller passed no field updates.
    """
    paths.ensure_dirs()
    existing = get(decision_id)
    if existing is None:
        return {"success": False, "error": f"decision {decision_id} not found"}

    updates: dict[str, Any] = {}
    if do_not_revert is not None:
        updates["do_not_revert"] = bool(do_not_revert)
    if tags is not None:
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            return {"success": False, "error": "tags must be a list[str]"}
        updates["tags"] = tags
    if is_outdated is not None:
        # Setting the outdated tombstone on a protected decision is the same
        # back door as mark_outdated — gate it behind force. Clearing it
        # (is_outdated=False) is always allowed.
        if bool(is_outdated) and existing.get("do_not_revert") and not force:
            return {
                "success": False,
                "error": (
                    f"decision {decision_id} is do_not_revert (protected); "
                    f"pass force=True to mark it outdated, or use supersede_decision."
                ),
                "do_not_revert": True,
            }
        updates["is_outdated"] = bool(is_outdated)

    if not updates:
        return {"success": True, "decision_id": decision_id, "updates": {}}

    amendment = _amendment(decision_id, **updates)
    jsonl_store.append(paths.decisions_path(), amendment)
    rebuild_indexes()
    return {"success": True, "decision_id": decision_id, "updates": updates}


def supersede(
    old_id: str,
    new_decision: str,
    reason: str,
    *,
    file_path: str | None = None,
    do_not_revert: bool = False,
    tags: list[str] | None = None,
    symbol: str | None = None,
    context: str | None = None,
    alternatives_considered: list[str] | None = None,
    would_re_examine_if: str | None = None,
) -> dict[str, Any]:
    """Append a new decision; amend the old to is_superseded=True.

    v3.0.0 (2026-05-22 round-2 G5 fix): when ``file_path`` is None,
    INHERIT from the superseded decision. Pre-fix, the new decision
    would land with file_path=None — silently detaching it from the
    file the old decision was protecting. The DecisionLock policy
    then couldn't fire on edits to that file (it filters by
    file_path). Same inheritance for ``tags``. Callers wanting to
    explicitly detach can still pass ``file_path=""`` — only ``None``
    triggers the inheritance.

    v3.7.0 (Phase 30 follow-up): ``symbol`` / ``context`` /
    ``alternatives_considered`` / ``would_re_examine_if`` are now threaded onto
    the new decision so supersede-on-write can't silently DROP a region-lock
    scope, the rationale, or the counter-decision fields. ``symbol`` inherits
    from the old decision when None; ``context`` falls back to the
    ``[supersedes …]`` marker only when the caller passes none.
    """
    paths.ensure_dirs()
    old = get(old_id)
    if old is None:
        return {"success": False, "error": f"decision {old_id} not found"}

    # Refuse to supersede a decision that is ALREADY superseded. Without this,
    # two stale views (two IDEs, or a retried call) each supersede the same
    # decision and produce TWO contradictory ACTIVE decisions, while the old
    # record's `superseded_by` is overwritten to point at only the last one —
    # a forked chain. Callers must supersede the current HEAD of the chain, so
    # we point them at it. (Concurrent cross-IDE supersession that races through
    # a git merge is the consensus subsystem's job; this closes the common
    # local/sequential fork.)
    if old.get("is_superseded") or old.get("superseded_by"):
        successor = old.get("superseded_by")
        return {
            "success": False,
            "error": (
                f"decision {old_id} is already superseded"
                + (f" by {successor}" if successor else "")
                + "; supersede the current decision instead"
            ),
            "superseded_by": successor,
        }

    effective_file_path = file_path if file_path is not None else old.get("file_path")
    effective_tags = tags if tags is not None else old.get("tags")
    effective_symbol = symbol if symbol is not None else old.get("symbol")
    supersede_marker = f"[supersedes {old_id}: {reason}]"
    effective_context = (
        f"{context}\n{supersede_marker}" if context else supersede_marker
    )

    new_id = record(
        decision=new_decision,
        file_path=effective_file_path,
        symbol=effective_symbol,
        context=effective_context,
        do_not_revert=do_not_revert,
        tags=effective_tags,
        alternatives_considered=alternatives_considered,
        would_re_examine_if=would_re_examine_if,
    )
    amendment = _amendment(old_id, is_superseded=True, superseded_by=new_id)
    jsonl_store.append(paths.decisions_path(), amendment)
    rebuild_indexes()
    return {
        "success": True,
        "old_id": old_id,
        "new_id": new_id,
        "reason": reason,
    }


# ─── Index maintenance ──────────────────────────────────────────────


def find_semantic_duplicates(*, threshold: float = 0.75) -> list[dict[str, Any]]:
    """Tier-1 (semantic) surface: cluster ACTIVE decisions whose TEXT is a
    near-duplicate even though their ids differ (two engineers recorded the
    same decision in different words).

    Reporting only — the pairs are SURFACED for a human/agent to merge via
    supersede_decision, never auto-merged. The structural tier (repair_ids) is
    authoritative for correctness; the semantic tier escalates, so it can't
    silently destroy or mis-merge a genuine decision. O(n^2) over active
    decisions; fine for the bounded decision log.
    """
    from mcp_server.storage import reconcile

    active = list_all(limit=100000)["decisions"]
    pairs: list[dict[str, Any]] = []
    for i, a in enumerate(active):
        a_text = a.get("decision") or ""
        for b in active[i + 1 :]:
            c = reconcile.classify(
                a_text,
                b.get("decision") or "",
                b_protected=bool(b.get("do_not_revert")),
            )
            if c["kind"] == reconcile.KIND_DUPLICATE and c["similarity"] >= threshold:
                pairs.append(
                    {
                        "a_id": a.get("id"),
                        "b_id": b.get("id"),
                        "similarity": round(c["similarity"], 4),
                    }
                )
    pairs.sort(key=lambda p: (-p["similarity"], str(p["a_id"]), str(p["b_id"])))
    return pairs


def repair_ids(*, apply: bool = False) -> dict[str, Any]:
    """Detect (and optionally repair) base-id collisions in decisions.jsonl.

    v3.7.0 (Phase 25) cross-engineer surface. Two engineers who share a repo
    can both mint the same id; ``git merge`` combines the appended lines
    cleanly and ``read_merged`` then silently shadows one. This runs the
    deterministic :func:`id_repair.normalize` over the raw store:

      - ``apply=False`` (default): report only — how many collisions/dups and
        the id remap, without writing.
      - ``apply=True``: atomically rewrite decisions.jsonl with the normalized
        records (winners keep their id, losers get content-derived ids,
        byte-identical dups dropped) and rebuild all indexes.

    Idempotent: a store with no collisions is unchanged. Returns
    ``{collisions, deduped, remap, applied, changed}``.
    """
    from mcp_server.storage import id_repair

    path = paths.decisions_path()

    if not apply:
        # Report-only: a shared-lock read is enough because nothing is written,
        # so there is no read-vs-write window to lose an append in.
        raw, malformed = jsonl_store.read_records_and_malformed(path)
        result = id_repair.normalize(raw)
        return {
            "collisions": result["collisions"],
            "deduped": result["deduped"],
            "remap": result["remap"],
            "malformed_preserved": len(malformed),
            "changed": bool(result["collisions"] or result["deduped"]),
            "applied": False,
        }

    # Applying: read + normalize + rewrite must happen under ONE exclusive lock.
    # Previously the read released its shared lock before the rewrite took the
    # exclusive one, so any decision appended in that window was destroyed by
    # the full-file rewrite. This repair runs at EVERY server start
    # (_mig_v370_repair_collisions), and this user runs several MCP servers
    # concurrently — one window recording a decision while another boots was
    # enough to lose it. transform_all closes the window (same discipline as
    # jsonl_store.compact).
    result = jsonl_store.transform_all(
        path,
        id_repair.normalize,
        # A clean store is left untouched — no rewrite on every boot.
        should_write=lambda r: bool(r["collisions"] or r["deduped"]),
    )
    changed = bool(result["collisions"] or result["deduped"])
    malformed_count = result.get("malformed_preserved", 0)

    applied = False
    if changed:
        if malformed_count:
            logger.warning(
                "decisions_store.repair_ids: preserved %d malformed line(s) "
                "verbatim through the rewrite (run `codevira doctor` to clean).",
                malformed_count,
            )
        rebuild_indexes()
        applied = True

    return {
        "collisions": result["collisions"],
        "deduped": result["deduped"],
        "remap": result["remap"],
        "malformed_preserved": malformed_count,
        "changed": changed,
        "applied": applied,
    }


def rebuild_indexes() -> None:
    """Full rebuild of manifest + digest + FTS5 from decisions.jsonl.

    Called after amendments (mark_protected, supersede) and on
    ``codevira sync``. Also triggers an AGENTS.md regen so the slim
    contract reflects the new state.

    4.0 Step 4: this is the single chokepoint every amendment AND the
    id-repair rewrite already funnels through, so dropping the read
    caches here covers every in-place rewrite at once. The (mtime, size)
    key already catches appends; a rewrite that happened to preserve both
    would not, and ``repair_ids`` genuinely rewrites the file.
    """
    invalidate_merged_cache()
    fts5_index.invalidate_staleness_cache()

    paths.ensure_dirs()
    try:
        manifest.regenerate(paths.decisions_path(), paths.manifest_path())
    except Exception as exc:  # noqa: BLE001
        logger.warning("decisions_store.rebuild_indexes: manifest failed: %s", exc)
    try:
        digest.regenerate(paths.decisions_path(), paths.digest_path())
    except Exception as exc:  # noqa: BLE001
        logger.warning("decisions_store.rebuild_indexes: digest failed: %s", exc)
    try:
        fts5_index.rebuild_from_jsonl(paths.decisions_path(), paths.fts5_path())
    except Exception as exc:  # noqa: BLE001
        logger.warning("decisions_store.rebuild_indexes: FTS5 failed: %s", exc)
    _sync_agents_md_best_effort()


def _sync_agents_md_best_effort() -> None:
    """Regenerate AGENTS.md from current decisions. Never raises (P9)."""
    try:
        from mcp_server.storage import agents_md_generator

        agents_md_generator.regenerate()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "decisions_store._sync_agents_md_best_effort: AGENTS.md regen failed: %s",
            exc,
        )


# ─── Helpers ────────────────────────────────────────────────────────


def _truncate(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[: cap - 1] + "…"


def one_line_summary(text: str | None, cap: int = 140) -> str:
    """Collapse ``text`` to a single line ≤ ``cap`` chars (E1, Phase 19).

    Kept as the public name three call sites and a test module already use.
    The implementation moved to ``storage.text.clip`` so ``digest`` and
    ``decision_lock`` — which cannot import this module without a cycle —
    stopped growing their own copies of it. See that module's docstring.
    """
    return text_util.clip(text, cap)
