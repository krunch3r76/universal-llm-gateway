"""Parse BIND marker lines from assistant text (Shape C grammar).

One line per bind: set/replace, retract, optional ``next`` pointer, or legacy
unkeyed closing line stored under ``_closing``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_BIND_PREFIX = "BIND"

_RE_NEXT = re.compile(r"^BIND\s+next:\s*(.+)$", re.IGNORECASE)
_RE_RETRACT = re.compile(r"^BIND\s+-([^:\s]+):\s*(.+)$", re.IGNORECASE)
_RE_LEGACY = re.compile(r"^BIND:\s*(.+)$", re.IGNORECASE)
_RE_SET = re.compile(r"^BIND\s+([^:\s-][^:]*):\s*(.+)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class BindMarker:
    """One parsed BIND line from an agent response."""

    kind: Literal["set", "retract", "next", "legacy"]
    key: str | None
    text: str


def parse_bind_line(line: str) -> BindMarker | None:
    """Parse a single trimmed line; return None if it is not a BIND marker."""
    stripped = line.strip()
    if not stripped.upper().startswith(_BIND_PREFIX):
        return None
    m = _RE_NEXT.match(stripped)
    if m:
        return BindMarker(kind="next", key=None, text=m.group(1).strip())
    m = _RE_RETRACT.match(stripped)
    if m:
        return BindMarker(kind="retract", key=m.group(1).strip(), text=m.group(2).strip())
    m = _RE_LEGACY.match(stripped)
    if m:
        return BindMarker(kind="legacy", key="_closing", text=m.group(1).strip())
    m = _RE_SET.match(stripped)
    if m:
        key = m.group(1).strip()
        if key.lower() == "next":
            return None
        return BindMarker(kind="set", key=key, text=m.group(2).strip())
    return None


def extract_bind_markers(text: str) -> list[BindMarker]:
    """Scan ``text`` line-by-line and return BIND markers in document order."""
    if not text:
        return []
    out: list[BindMarker] = []
    for line in text.splitlines():
        marker = parse_bind_line(line)
        if marker is not None:
            out.append(marker)
    return out
