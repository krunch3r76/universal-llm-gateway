"""Sidebar title and wake gate for a warm liaison chat.

Callers are the bridge watcher and the debug-port driver. The open paste
asks the agent to rename the chat; this module decides whether a later wake
may paste. A bus ``TAB_READY`` does not satisfy the gate. The driver must
observe the active sidebar title and get an exact match first.

The wake line stays ``BRIDGE_WAKE thread=<id> turn=<n>`` (optionally ``tab=``,
``to=``, ``from=``, and ``head=``) so an existing liaison prompt still
recognizes it. The message body stays on the agent bus.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

# Leaf constant: must match agent_bus_store.turns_models.TAB_UUID_RE. Do not import
# turns_models here — that loads agent_bus_store.__init__ → server → endpoint_subscriptions
# → wake_delivery while chat_surface is still initializing (cdp_ask / interlocutor crash).
TAB_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

_TAB_UUID = TAB_UUID_RE.pattern.removeprefix("^").removesuffix("$")
_TAB_WAKE_SUFFIX = rf"(?:\s+tab={_TAB_UUID})?"
_WAKE_MAILBOX = r"[a-z0-9-]{1,64}"
_WAKE_FROM = rf"(?:{_WAKE_MAILBOX}|unknown)"
_WAKE_ROUTE_SUFFIX = rf"(?:\s+to={_WAKE_MAILBOX})?(?:\s+from={_WAKE_FROM})?"
_WAKE_HEAD = r"[A-Z][A-Z0-9_-]*"
_WAKE_HEAD_SUFFIX = rf"(?:\s+head={_WAKE_HEAD}(?:,{_WAKE_HEAD})*)?"
_STALE_WAKE_LINE = re.compile(
    rf"^BRIDGE_WAKE\s+thread=\S+\s+turn=\d+(?:,\d+)*{_TAB_WAKE_SUFFIX}{_WAKE_ROUTE_SUFFIX}{_WAKE_HEAD_SUFFIX}$"
)
_STALE_WAKE_PREFIX_JS = r"^BRIDGE_WAKE\s+thread=\S+\s+turn=\d+(?:,\d+)*"
_WAKE_ROUTE_SUFFIX_JS = (
    rf"(?:\s+tab={_TAB_UUID})?(?:\s+to={_WAKE_MAILBOX})?(?:\s+from={_WAKE_FROM})?"
)
_TAB_WAKE_SUFFIX_JS = _WAKE_ROUTE_SUFFIX_JS
STALE_WAKE_LINES_JS = (
    "lines.length>0&&lines.every(l=>"
    f"/{_STALE_WAKE_PREFIX_JS}{_TAB_WAKE_SUFFIX_JS}{_WAKE_HEAD_SUFFIX}$/.test(l)"
    ")"
)


def stale_wake_lines_js(operand: str) -> str:
    """JavaScript expression: true when every non-empty line matches the wake regex."""
    return (
        f"(()=>{{const lines=String({operand}||'').trim().split(/\\n+/).map(s=>s.trim())"
        f".filter(Boolean);return {STALE_WAKE_LINES_JS};}})()"
    )


def chat_title(
    thread: str = "",
    slug: str = "",
    *,
    title: str | None = None,
) -> str:
    """Sidebar title both the opener and the selector use.

    When ``title`` is provided and non-empty, that exact single-line string
    is returned (for example a Grok Bot sidebar name like ``Grok Coordinator 1``).
    Otherwise ``thread`` and ``slug`` are stripped and joined as
    ``"<thread> <slug>"``. Either one empty, or a newline in any input,
    raises ``ValueError`` so a wake cannot target a blank or multi-line row.
    No I/O.
    """
    if title is not None and str(title).strip():
        return _one_line(str(title), "title")
    thread_s = _one_line(thread, "thread")
    slug_s = _one_line(slug, "slug")
    return f"{thread_s} {slug_s}"


def normalize_agent_id(agent_id: str | None) -> str:
    """Normalize an optional surface agent UUID/id (single line, stripped)."""
    if agent_id is None or not str(agent_id).strip():
        return ""
    return _one_line(str(agent_id), "agent_id")


def name_instruction(title: str) -> str:
    """First-paste sentence that creates the title selection will look up.

    The agent renames the chat to ``title`` and posts ``TAB_READY`` only
    after that rename. Cursor's open template already carries a longer form
    of this sentence; Grok Bot and any new surface use this one. No I/O.
    """
    exact = _one_line(title, "title")
    return (
        f"Name this chat exactly {exact!r}. "
        "Post TAB_READY only after the sidebar shows that title. "
        "Do not post TAB_READY before the rename."
    )


def exchange_line(sender: str, seat: str, body: str) -> str:
    """Composer paste for one bus turn body (stage-manager exchange, not BRIDGE_WAKE).

    Three header lines (``from``, ``seat``, ``relayed: no``), blank line, then
    ``body``. Raises ``ValueError`` when any argument is empty after strip.
    No I/O.
    """
    sender_s = (sender or "").strip()
    seat_s = (seat or "").strip()
    body_s = (body or "").strip()
    if not sender_s or not seat_s or not body_s:
        raise ValueError("sender, seat, and body must be non-empty after strip")
    return f"from: {sender_s}\nseat: {seat_s}\nrelayed: no\n\n{body_s}"


def exchange_lines(rows: Sequence[dict[str, Any]]) -> str:
    """Join exchange pastes for claimed wake rows, or empty when any row is incomplete.

    Returns ``""`` when ``rows`` is empty, when any row lacks a non-empty
    ``body``, or when no sender is present in ``from`` or ``from_agent``.
    Otherwise sorts by ``turn_number`` and joins ``exchange_line(sender, sender, body)``
    blocks separated by a blank line. No I/O.
    """
    if not rows:
        return ""
    ordered = sorted(rows, key=lambda r: int(r.get("turn_number") or 0))
    blocks: list[str] = []
    for row in ordered:
        body = str(row.get("body") or "").strip()
        if not body:
            return ""
        sender = str(row.get("from") or row.get("from_agent") or "").strip()
        if not sender:
            return ""
        blocks.append(exchange_line(sender, sender, body))
    return "\n\n".join(blocks)


def _guard_wake_mailbox(value: object) -> str | None:
    text = str(value or "").strip().lower()
    if re.fullmatch(_WAKE_MAILBOX, text):
        return text
    return None


def _guard_wake_from(value: object) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return "unknown"
    if re.fullmatch(_WAKE_MAILBOX, text):
        return text
    return "unknown"


def _guard_wake_head(value: object) -> str:
    """Return a grammar-valid head token or UNKNOWN; no strip or case transform."""
    if not isinstance(value, str):
        return "UNKNOWN"
    if len(value) > 32:
        return "UNKNOWN"
    if re.fullmatch(_WAKE_HEAD, value):
        return value
    return "UNKNOWN"


def wake_line(
    thread: str,
    turn: int | str | Sequence[int],
    *,
    tab: str | None = None,
    mailbox: str | None = None,
    from_sender: str | None = None,
    heads: Mapping[str, str] | None = None,
) -> str:
    """Fixed paste for one or more bus turns. The turn body is not included.

    ``turn`` may be a positive int, a comma-separated string of positive ints,
    or a non-empty sequence of positive ints (sorted and deduplicated).
    The thread id is a single line. Optional ``tab`` appends one `` tab=<uuid>``.
    Optional ``mailbox`` and ``from_sender`` append guarded ``to=`` and ``from=``.
    Optional ``heads`` maps decimal turn strings to classes; values are checked
    against the head grammar only (not closed-set membership). Invalid mailbox
    shape omits ``to=``; invalid ``from_sender`` becomes ``from=unknown``.
    No I/O.
    """
    thread_s = _one_line(thread, "thread")
    turn_s = _format_wake_turns(turn)
    line = f"BRIDGE_WAKE thread={thread_s} turn={turn_s}"
    if tab:
        tab_s = str(tab).strip().lower()
        if TAB_UUID_RE.match(tab_s):
            line += f" tab={tab_s}"
    if mailbox is not None:
        guarded_mailbox = _guard_wake_mailbox(mailbox)
        if guarded_mailbox is not None:
            line += f" to={guarded_mailbox}"
    if from_sender is not None:
        line += f" from={_guard_wake_from(from_sender)}"
    if heads:
        line += " head=" + ",".join(
            _guard_wake_head(heads.get(t)) for t in turn_s.split(",")
        )
    return line


def wake_lines(
    groups: Sequence[dict[str, Any]],
    *,
    tab: str | None = None,
    mailbox: str | None = None,
    from_sender: str | None = None,
) -> str:
    """Multi-line paste: one ``wake_line`` per group in caller order.

    Each group must carry ``thread_id`` and ``turn`` (same shapes as ``wake_line``).
    A single group is byte-identical to ``wake_line`` for that thread and turn set.
    Optional ``tab``, ``mailbox``, and ``from_sender`` are appended on the first
    line only. Each group may carry ``heads`` for that line's ``head=`` suffix.
    """
    if not groups:
        raise ValueError("groups must be non-empty")
    lines = [
        wake_line(
            str(g["thread_id"]),
            g["turn"],
            tab=tab if i == 0 else None,
            mailbox=mailbox if i == 0 else None,
            from_sender=from_sender if i == 0 else None,
            heads=g.get("heads"),
        )
        for i, g in enumerate(groups)
    ]
    return "\n".join(lines)


def is_stale_wake_draft(draft: str) -> bool:
    """True when every non-empty line is a prior wake line, including optional head=."""
    text = str(draft or "").strip()
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return bool(lines) and all(_STALE_WAKE_LINE.match(ln) for ln in lines)


def _format_wake_turns(turn: int | str | Sequence[int]) -> str:
    if isinstance(turn, bool):
        raise ValueError("turn must be a positive int or non-empty turn list")
    if isinstance(turn, int):
        if turn < 1:
            raise ValueError("turn must be a positive int")
        return str(turn)
    if isinstance(turn, str):
        parts = [p.strip() for p in turn.split(",") if p.strip()]
        if not parts or not all(p.isdigit() and int(p) >= 1 for p in parts):
            raise ValueError("turn must be a positive int or comma-separated positive ints")
        numbers = sorted({int(p) for p in parts})
        return ",".join(str(n) for n in numbers)
    if isinstance(turn, Sequence):
        numbers: list[int] = []
        for item in turn:
            if isinstance(item, bool) or not isinstance(item, int) or item < 1:
                raise ValueError("turn sequence must contain positive ints")
            numbers.append(item)
        if not numbers:
            raise ValueError("turn sequence must be non-empty")
        return ",".join(str(n) for n in sorted(set(numbers)))
    raise ValueError("turn must be a positive int or non-empty turn list")


def selection_verdict(active_title: str | None, expected_title: str) -> dict[str, Any]:
    """Whether the driver may paste a wake into the focused chat.

    Exact string match against the active sidebar title. A prefix, a window
    title such as ``Cursor Agents``, or a missing row is not a match.
    Returns ``ok``, ``reason``, ``active_title``, and ``expected_title``.
    Reasons are ``match``, ``title_mismatch``, ``no_active_chat``, and
    ``empty_expected``. No I/O.
    """
    expected = (expected_title or "").strip()
    active = (active_title or "").strip()
    if not expected:
        reason = "empty_expected"
        ok = False
    elif not active:
        reason = "no_active_chat"
        ok = False
    elif active != expected:
        reason = "title_mismatch"
        ok = False
    else:
        reason = "match"
        ok = True
    return {
        "ok": ok,
        "reason": reason,
        "active_title": active,
        "expected_title": expected,
    }


def _one_line(value: str, label: str) -> str:
    text = (value or "").strip()
    if not text or "\n" in text or "\r" in text:
        raise ValueError(f"{label} must be a single non-empty line")
    return text
