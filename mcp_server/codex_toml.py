"""codex_toml.py — surgical, text-level edits of ``[mcp_servers.<name>]`` tables.

Codex keeps its MCP servers in ``~/.codex/config.toml``. The stdlib can READ
TOML (``tomllib``, 3.11+; ``tomli`` is the declared backport for 3.10) but not
write it, and a parse-and-redump would drop the user's comments and layout. So
this module edits the TEXT: it replaces, inserts or removes exactly one
``[mcp_servers.<name>]`` table (plus its ``[mcp_servers.<name>.*]`` sub-tables)
and leaves every other byte alone.

Safety net: a hand-rolled line scanner can misjudge exotic TOML, so every edit
is verified by parsing the before and after text with a real parser. The edit
is accepted only if the parsed result differs from the original in that one
server and nowhere else. Anything ambiguous raises :class:`TomlEditRefused`
and the caller leaves the file untouched.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any


class TomlEditRefused(Exception):
    """The file cannot be edited unambiguously; it must be left untouched."""


def _loads(text: str) -> dict:
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:  # Python 3.10 — stdlib tomllib absent
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ModuleNotFoundError as e:  # pragma: no cover - tomli is a dependency
            raise TomlEditRefused("no TOML parser available (tomli)") from e
    try:
        return tomllib.loads(text)
    except Exception as e:  # tomllib.TOMLDecodeError; kept broad on purpose
        raise TomlEditRefused(f"not valid TOML ({e}); left untouched") from e


def parse(text: str) -> dict:
    """Parse TOML text, raising :class:`TomlEditRefused` if it is invalid."""
    return _loads(text)


# ---------------------------------------------------------------------------
# scanning
# ---------------------------------------------------------------------------


def _header_path(stripped: str) -> tuple[tuple[str, ...], bool] | None:
    """``(key path, is_array_of_tables)`` if ``stripped`` is a table header."""
    if not stripped.startswith("["):
        return None
    try:
        d = _loads(stripped + "\n")
    except TomlEditRefused:
        return None
    path: list[str] = []
    cur: Any = d
    is_array = False
    while True:
        if isinstance(cur, list):
            is_array = True
            cur = cur[0] if cur else {}
        if isinstance(cur, dict) and len(cur) == 1:
            ((k, cur),) = cur.items()
            path.append(k)
            continue
        break
    return (tuple(path), is_array) if path else None


class _Scan:
    """Header positions and per-line 'content' flags of one TOML text."""

    def __init__(self, text: str) -> None:
        self.lines = text.splitlines(keepends=True)
        self.headers: list[tuple[int, tuple[str, ...], bool]] = []
        self.content: list[bool] = []  # False = blank line or whole-line comment
        ml: str | None = None  # open multi-line string delimiter
        for i, line in enumerate(self.lines):
            stripped = line.strip()
            if ml is not None:
                self.content.append(True)
                if ml in line:
                    ml = None
                continue
            is_trivia = stripped == "" or stripped.startswith("#")
            self.content.append(not is_trivia)
            if is_trivia:
                continue
            hp = _header_path(stripped)
            if hp is not None:
                self.headers.append((i, hp[0], hp[1]))
                continue
            for delim in ('"""', "'''"):
                if line.count(delim) % 2 == 1:
                    ml = delim
                    break

    def span(self, name: str) -> tuple[int, int] | None:
        """Line range [start, end) of the server's table(s); None if absent."""
        ours = [
            (i, arr)
            for i, p, arr in self.headers
            if len(p) >= 2 and p[0] == "mcp_servers" and p[1] == name
        ]
        if not ours:
            return None
        if any(arr for _, arr in ours):
            raise TomlEditRefused(
                f"mcp_servers.{name} is an array of tables; left untouched"
            )
        first, last = ours[0][0], ours[-1][0]
        in_between = [
            i
            for i, p, _ in self.headers
            if first < i < last
            and not (len(p) >= 2 and p[0] == "mcp_servers" and p[1] == name)
        ]
        if in_between:
            raise TomlEditRefused(
                f"the tables of mcp_servers.{name} are interleaved with other "
                "tables; left untouched"
            )
        nxt = [i for i, _, _ in self.headers if i > last]
        end = nxt[0] if nxt else len(self.lines)
        while end > last + 1 and not self.content[end - 1]:
            end -= 1  # trailing blank lines / comments belong to what follows
        return first, end


def _normalize_empty(d: dict) -> dict:
    d = copy.deepcopy(d)
    if d.get("mcp_servers") == {}:
        del d["mcp_servers"]
    return d


def _servers_of(parsed: dict) -> dict:
    s = parsed.get("mcp_servers", {})
    if not isinstance(s, dict):
        raise TomlEditRefused("mcp_servers is not a table; left untouched")
    return s


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------


def eol_of(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def get_block(text: str, name: str) -> str | None:
    """The verbatim text of the server's table(s), or None if absent."""
    scan = _Scan(text)
    sp = scan.span(name)
    return None if sp is None else "".join(scan.lines[sp[0] : sp[1]])


def get_entry(text: str, name: str) -> dict | None:
    """The parsed server entry; raises if it is defined in a way we cannot edit."""
    parsed = _loads(text)
    entry = _servers_of(parsed).get(name)
    scan = _Scan(text)
    if entry is not None and scan.span(name) is None:
        raise TomlEditRefused(
            f"mcp_servers.{name} is defined through dotted keys or an inline "
            "table, not a [mcp_servers.*] table; left untouched"
        )
    return entry if isinstance(entry, dict) else None


def server_entries(text: str) -> dict[str, dict]:
    """Every ``mcp_servers`` entry (best effort; {} if the text is unusable)."""
    try:
        return {
            k: v for k, v in _servers_of(_loads(text)).items() if isinstance(v, dict)
        }
    except TomlEditRefused:
        return {}


def _verify(before: str, after: str, name: str, expect_block: str | None) -> None:
    b = _loads(before)
    a = _loads(after)
    exp = copy.deepcopy(b)
    servers = _servers_of(exp)
    if expect_block is None:
        servers.pop(name, None)
    else:
        new = _servers_of(_loads(expect_block)).get(name)
        if not isinstance(new, dict):
            raise TomlEditRefused("internal error: replacement is not a table")
        exp.setdefault("mcp_servers", servers)[name] = new
    if _normalize_empty(a) != _normalize_empty(exp):
        raise TomlEditRefused(
            "the edit would change more than the codevira entry; left untouched"
        )


def set_block(text: str, name: str, block: str) -> tuple[str, str | None, bool]:
    """Replace (or append) the server's table with ``block``.

    Returns ``(new_text, original_block_or_None, separator_added)``. ``block``
    must end with a newline. Raises :class:`TomlEditRefused` when unsafe.
    """
    get_entry(text, name)  # refuses dotted-key / inline definitions
    scan = _Scan(text)
    sp = scan.span(name)
    eol = eol_of(text)
    block = block.replace("\r\n", "\n").replace("\n", eol)
    sep = False
    if sp is not None:
        original = "".join(scan.lines[sp[0] : sp[1]])
        new = "".join(scan.lines[: sp[0]]) + block + "".join(scan.lines[sp[1] :])
    else:
        original = None
        head = text
        if head and not head.endswith(("\n", "\r")):
            head += eol
        hl = head.splitlines()
        if hl and hl[-1].strip() != "":
            head += eol
            sep = True
        new = head + block
    _verify(text, new, name, block)
    return new, original, sep


def remove_block(text: str, name: str, *, drop_separator: bool = False) -> str:
    """Delete the server's table(s). A no-op if absent."""
    get_entry(text, name)
    scan = _Scan(text)
    sp = scan.span(name)
    if sp is None:
        return text
    lines = scan.lines[: sp[0]] + scan.lines[sp[1] :]
    if drop_separator and sp[1] == len(scan.lines) and lines and not lines[-1].strip():
        lines.pop()
    new = "".join(lines)
    _verify(text, new, name, None)
    return new


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------

_BARE = re.compile(r"^[A-Za-z0-9_-]+$")


def key(k: str) -> str:
    return k if _BARE.match(k) else json.dumps(k, ensure_ascii=False)


def string(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def render_http_block(name: str, url: str, headers: dict[str, str]) -> str:
    inline = ", ".join(f"{string(k)} = {string(v)}" for k, v in headers.items())
    return (
        f"[mcp_servers.{key(name)}]\n"
        f"url = {string(url)}\n"
        f"http_headers = {{ {inline} }}\n"
    )


def render_stdio_block(
    name: str, command: str, args: list[str], env: dict[str, str]
) -> str:
    out = (
        f"[mcp_servers.{key(name)}]\n"
        f"command = {string(command)}\n"
        f"args = [{', '.join(string(a) for a in args)}]\n"
    )
    if env:
        out += f"\n[mcp_servers.{key(name)}.env]\n"
        for k, v in env.items():
            out += f"{key(k)} = {string(v)}\n"
    return out
