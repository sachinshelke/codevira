"""Decoding config files other programs wrote.

Editor configs are UTF-8, but Windows tools save them other ways too:
PowerShell 5.1 and Notepad put a byte-order mark in front of UTF-8, and
Windows PowerShell's ``>`` / ``Out-File`` and Notepad's "Unicode" option write
UTF-16. Every form with a BOM decodes without loss, so it is read; the file is
written back as UTF-8, which is what the editors themselves read.

Text with no BOM that is not UTF-8 (an ANSI code page) is still refused:
guessing its encoding and writing the guess back could alter someone else's
file.
"""

from __future__ import annotations

import codecs
from pathlib import Path

_BOMS = (
    # UTF-32 first: its little-endian BOM starts with UTF-16's.
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def decode_config_bytes(raw: bytes) -> str:
    """Text of a config file. Raises ``UnicodeDecodeError`` as UTF-8 would."""
    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            return raw.decode(encoding)  # the codec consumes its BOM
    return raw.decode("utf-8-sig")


def read_config_text(path: Path) -> str:
    """``Path.read_text`` for a config file. Same errors, more encodings."""
    return decode_config_bytes(Path(path).read_bytes())
