"""Legacy review-verdict line patterns and restricted token sets (I1a).

Families 1–7 import from here; grammar.classify stays in ``grammar.py``.
Presence-only routing (not verdict harvest) stays local: ``bus_watch`` liaison
modules (``liaison_l24_l28``, ``endpoint_wake_dispatcher``,
``judgment_consult_coverage``, ``liaison_conductor_attention``) and
``grokbot_egress_watch_io`` terminal-subject classifiers.

| Family | Pattern | Accepted set |
|---|---|---|
| 1, 1b | ``CANONICAL_VERDICT_RE`` | ``COMMIT_BINDING_TOKENS`` |
| 2 | ``VERDICT_LINE_RE`` | any |
| 3 | ``INDENTED_VERDICT_LINE_RE`` | any |
| 4 | ``MERITS_*``, ``GATE6_*``, ``STANDALONE_VERDICT_RE`` | merits / gate-6 sets |
| 5 | ``G4_VERDICT_WITHHOLD_RE`` | ``G4_WITHHOLD_TOKENS`` |
| 6 | ``ARCHIVE_VERDICT_RE``, ``STANDALONE_VERDICT_RE`` | archive / any |
| 7 | ``VERDICT_TOKEN_RE`` | any (disposition map in caller) |
"""

from __future__ import annotations

import re

from markdown_fence import unfenced_line_starts

COMMIT_BINDING_TOKENS = frozenset({"APPROVE", "REQUEST_CHANGES"})
MERITS_ADVANCE_TOKENS = frozenset({"ADMIT", "RATIFY"})
MERITS_AMEND_TOKENS = frozenset({"ADMIT_WITH_AMENDMENTS", "RATIFY_WITH_CONDITIONS"})
MERITS_BLOCK_TOKENS = frozenset({"RETURN", "SCOPE-DRIFT", "SCOPE_DRIFT", "REJECT"})
MERITS_ADVANCE_ALIASES = frozenset({"PASS", "APPROVE", "SHIP"})
G4_WITHHOLD_TOKENS = frozenset(
    {"AMEND", "REVISE", "REJECT", "BLOCK", "WITHHOLD", "FAIL"}
)
ARCHIVE_VERDICT_TOKENS = frozenset(
    {"approve", "request_changes", "pass", "fail", "ship", "ratify"}
)
ATTESTATION_VERDICT_TOKENS = frozenset(
    {"APPROVE", "APPROVE-WITH-CHANGES", "REQUEST_CHANGES", "REJECT"}
)

MERITS_TOKEN_PATTERN = (
    r"ADMIT_WITH_AMENDMENTS|ADMIT|"
    r"RATIFY_WITH_CONDITIONS|RATIFY-WITH-CONDITIONS|RATIFY|"
    r"REJECT|RETURN_TO_DESIGN|RETURN-TO-DESIGN|RETURN|SCOPE-DRIFT|SCOPE_DRIFT"
)

CANONICAL_VERDICT_RE = re.compile(
    r"(?im)^VERDICT:[ \t]+(APPROVE|REQUEST_CHANGES)[ \t]+"
    r"range=([0-9a-f]{40})\.\.([0-9a-f]{40})[ \t]+head=\3"
    r"(?:[ \t]+fixes=([0-9a-f]{40}))?[ \t]*$"
)
VERDICT_LINE_RE = re.compile(r"(?m)^(VERDICT:[^\n]*)$")
INDENTED_VERDICT_LINE_RE = re.compile(r"(?m)^\s*(VERDICT:[^\n]*)$")
STANDALONE_VERDICT_RE = re.compile(
    r"(?m)^VERDICT:\s*(?P<raw>.+?)\s*$",
    re.IGNORECASE,
)
MERITS_RE = re.compile(
    rf"\*{{0,2}}\b(?:Merits(?:\s+(?:verdict|disposition))?|merits)\b\*{{0,2}}"
    rf"\s*[:\-—]\s*\*{{0,2}}\s*({MERITS_TOKEN_PATTERN})\b",
    re.IGNORECASE,
)
MERITS_SUBJECT_TOKEN_RE = re.compile(rf"\b({MERITS_TOKEN_PATTERN})\b")
GATE6_HEADING_VERDICT_RE = re.compile(
    r"^##\s*Verdict:\s*\*\*(?P<token>[^*]+)\*\*",
    re.IGNORECASE | re.MULTILINE,
)
GATE6_BOLD_VERDICT_RE = re.compile(
    r"^\*\*Verdict:\*\*\s*\*\*(?P<token>[^*]+)\*\*",
    re.IGNORECASE | re.MULTILINE,
)
G4_VERDICT_WITHHOLD_RE = re.compile(
    r"(?m)^##\s*(?:\d+\.\s*)?(?i:verdict)\s*$[^*]{0,400}?\*\*\s*"
    r"(?:VERDICT:\s*)?(AMEND|REVISE|REJECT|BLOCK|WITHHOLD|FAIL)\b"
)
ARCHIVE_VERDICT_RE = re.compile(
    r"(?im)^(?:verdict|r[_-]?verdict|merits)\s*[:=]\s*"
    r"(approve|request_changes|pass|fail|ship|ratify)\b"
)
VERDICT_TOKEN_RE = re.compile(r"^VERDICT:\s*(\S+)")


def unique_distinct_line(hits: list[str]) -> str | None:
    """One distinct value from *hits*, or None when zero or ambiguous."""
    distinct = list(dict.fromkeys(hits))
    if len(distinct) == 1:
        return distinct[0]
    return None


def unique_unfenced_verdict_line(text: str) -> str | None:
    """Single promoted column-0 ``VERDICT:`` line outside backtick fences."""
    return unique_distinct_line(unfenced_line_starts(VERDICT_LINE_RE, text))


__all__ = [
    "ARCHIVE_VERDICT_RE",
    "ARCHIVE_VERDICT_TOKENS",
    "ATTESTATION_VERDICT_TOKENS",
    "CANONICAL_VERDICT_RE",
    "COMMIT_BINDING_TOKENS",
    "G4_VERDICT_WITHHOLD_RE",
    "G4_WITHHOLD_TOKENS",
    "GATE6_BOLD_VERDICT_RE",
    "GATE6_HEADING_VERDICT_RE",
    "INDENTED_VERDICT_LINE_RE",
    "MERITS_ADVANCE_ALIASES",
    "MERITS_ADVANCE_TOKENS",
    "MERITS_AMEND_TOKENS",
    "MERITS_BLOCK_TOKENS",
    "MERITS_RE",
    "MERITS_SUBJECT_TOKEN_RE",
    "MERITS_TOKEN_PATTERN",
    "STANDALONE_VERDICT_RE",
    "VERDICT_LINE_RE",
    "VERDICT_TOKEN_RE",
    "unique_distinct_line",
    "unique_unfenced_verdict_line",
]
