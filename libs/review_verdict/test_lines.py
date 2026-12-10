"""Pins and fixture binds for ``review_verdict.lines`` (I1a)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agent_seat.dispatch_review_contract import harvest_promoted_verdict_with_coverage
from implement_admission.review_attestation_apply import _disposition_from_verdict_token

from review_verdict import lines as mod
from review_verdict.grammar import (
    VerdictAction,
    _parse_token_from_raw,
    parse_merits_line,
)
from review_verdict.lines import (
    ARCHIVE_VERDICT_RE,
    ARCHIVE_VERDICT_TOKENS,
    ATTESTATION_VERDICT_TOKENS,
    CANONICAL_VERDICT_RE,
    COMMIT_BINDING_TOKENS,
    G4_VERDICT_WITHHOLD_RE,
    G4_WITHHOLD_TOKENS,
    MERITS_ADVANCE_ALIASES,
    MERITS_ADVANCE_TOKENS,
    MERITS_AMEND_TOKENS,
    MERITS_BLOCK_TOKENS,
    MERITS_RE,
    MERITS_TOKEN_PATTERN,
    unique_unfenced_verdict_line,
)

_FIXTURE = Path(__file__).with_name("fixtures") / "legacy_verdict_lines.json"

_BASE_PATTERNS: dict[str, tuple[str, int]] = {
    "CANONICAL_VERDICT_RE": (
        r"(?im)^VERDICT:[ \t]+(APPROVE|REQUEST_CHANGES)[ \t]+"
        r"range=([0-9a-f]{40})\.\.([0-9a-f]{40})[ \t]+head=\3"
        r"(?:[ \t]+fixes=([0-9a-f]{40}))?[ \t]*$",
        42,
    ),
    "VERDICT_LINE_RE": (r"(?m)^(VERDICT:[^\n]*)$", 40),
    "INDENTED_VERDICT_LINE_RE": (r"(?m)^\s*(VERDICT:[^\n]*)$", 40),
    "STANDALONE_VERDICT_RE": (
        r"(?m)^VERDICT:\s*(?P<raw>.+?)\s*$",
        42,
    ),
    "MERITS_RE": (
        rf"\*{{0,2}}\b(?:Merits(?:\s+(?:verdict|disposition))?|merits)\b\*{{0,2}}"
        rf"\s*[:\-—]\s*\*{{0,2}}\s*({MERITS_TOKEN_PATTERN})\b",
        34,
    ),
    "MERITS_SUBJECT_TOKEN_RE": (rf"\b({MERITS_TOKEN_PATTERN})\b", 32),
    "GATE6_HEADING_VERDICT_RE": (
        r"^##\s*Verdict:\s*\*\*(?P<token>[^*]+)\*\*",
        42,
    ),
    "GATE6_BOLD_VERDICT_RE": (
        r"^\*\*Verdict:\*\*\s*\*\*(?P<token>[^*]+)\*\*",
        42,
    ),
    "G4_VERDICT_WITHHOLD_RE": (
        r"(?m)^##\s*(?:\d+\.\s*)?(?i:verdict)\s*$[^*]{0,400}?\*\*\s*"
        r"(?:VERDICT:\s*)?(AMEND|REVISE|REJECT|BLOCK|WITHHOLD|FAIL)\b",
        40,
    ),
    "ARCHIVE_VERDICT_RE": (
        r"(?im)^(?:verdict|r[_-]?verdict|merits)\s*[:=]\s*"
        r"(approve|request_changes|pass|fail|ship|ratify)\b",
        42,
    ),
    "VERDICT_TOKEN_RE": (r"^VERDICT:\s*(\S+)", 32),
}


@pytest.mark.parametrize("name", list(_BASE_PATTERNS))
def test_d2_pattern_identity(name: str) -> None:
    lit, flags = _BASE_PATTERNS[name]
    compiled = getattr(mod, name)
    assert compiled.pattern == lit
    assert compiled.flags == flags


def _fixture_value(key: str, text: str) -> str | None:
    if key == "unique_unfenced_verdict_line":
        return unique_unfenced_verdict_line(text)
    if key == "harvest_promoted_verdict":
        verdict, _ = harvest_promoted_verdict_with_coverage(text)
        return verdict
    compiled = getattr(mod, key)
    if key == "VERDICT_TOKEN_RE":
        m = compiled.match(text.strip())
        return None if m is None else m.group(1)
    m = compiled.search(text)
    if m is None:
        return None
    if "raw" in m.groupdict():
        return m.group("raw")
    if "token" in m.groupdict():
        return m.group("token")
    return m.group(1)


def test_fixture_cases() -> None:
    payload = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    assert payload["fixture"] == "legacy_verdict_lines"
    for case in payload["cases"]:
        text = case["text"]
        for key, expected in case.get("expect", {}).items():
            if key.startswith("ts_"):
                continue
            assert _fixture_value(key, text) == expected, f"{case['id']} {key}"


@pytest.mark.parametrize("token", COMMIT_BINDING_TOKENS)
def test_commit_binding_tokens_accept(token: str) -> None:
    sha = "c" * 40
    for spelling in (token, token.lower()):
        line = f"VERDICT: {spelling} range={sha}..{sha} head={sha}"
        assert CANONICAL_VERDICT_RE.search(line) is not None


def test_commit_binding_refuses_approve_with_changes() -> None:
    sha = "c" * 40
    line = f"VERDICT: APPROVE-WITH-CHANGES range={sha}..{sha} head={sha}"
    assert CANONICAL_VERDICT_RE.search(line) is None


@pytest.mark.parametrize("token", MERITS_ADVANCE_TOKENS)
def test_merits_advance_tokens(token: str) -> None:
    parsed = parse_merits_line(f"Merits: {token}")
    assert parsed.action is VerdictAction.ADVANCE


@pytest.mark.parametrize("token", MERITS_AMEND_TOKENS)
def test_merits_amend_tokens(token: str) -> None:
    parsed = parse_merits_line(f"Merits: {token}")
    assert parsed.action is VerdictAction.AMENDMENTS_REQUIRED


@pytest.mark.parametrize("token", MERITS_BLOCK_TOKENS)
def test_merits_block_tokens(token: str) -> None:
    parsed = parse_merits_line(f"Merits: {token}")
    assert parsed.action is VerdictAction.BLOCKED


def test_merits_union_refuses_pass() -> None:
    assert MERITS_RE.search("Merits: PASS") is None


@pytest.mark.parametrize("alias", MERITS_ADVANCE_ALIASES)
def test_merits_advance_aliases_on_standalone(alias: str) -> None:
    parsed = _parse_token_from_raw(alias)
    assert parsed.action is VerdictAction.ADVANCE


@pytest.mark.parametrize("token", G4_WITHHOLD_TOKENS)
def test_g4_withhold_tokens(token: str) -> None:
    body = f"## Verdict\n\n**{token}**"
    assert G4_VERDICT_WITHHOLD_RE.search(body) is not None


def test_g4_refuses_approve() -> None:
    assert G4_VERDICT_WITHHOLD_RE.search("## Verdict\n\n**APPROVE**") is None


@pytest.mark.parametrize("token", ARCHIVE_VERDICT_TOKENS)
def test_archive_tokens(token: str) -> None:
    assert ARCHIVE_VERDICT_RE.search(f"verdict: {token}\n") is not None


def test_archive_refuses_admit() -> None:
    assert ARCHIVE_VERDICT_RE.search("verdict: admit") is None


@pytest.mark.parametrize("token", ATTESTATION_VERDICT_TOKENS)
def test_attestation_disposition_tokens(token: str) -> None:
    assert _disposition_from_verdict_token(token) is not None


def test_attestation_refuses_pass_disposition() -> None:
    assert _disposition_from_verdict_token("PASS") is None


def test_import_grammar_after_lines() -> None:
    """No import cycle between lines and grammar."""
    import review_verdict.grammar as g  # noqa: F401

    assert g.parse_merits_line is not None
