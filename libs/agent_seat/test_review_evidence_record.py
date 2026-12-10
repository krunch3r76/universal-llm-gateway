"""Tests for descriptive review evidence record schema v2."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from review_verdict.lines import (
    ARCHIVE_VERDICT_RE,
    CANONICAL_VERDICT_RE,
    G4_VERDICT_WITHHOLD_RE,
    GATE6_BOLD_VERDICT_RE,
    GATE6_HEADING_VERDICT_RE,
    INDENTED_VERDICT_LINE_RE,
    STANDALONE_VERDICT_RE,
    VERDICT_LINE_RE,
    VERDICT_TOKEN_RE,
)

from agent_seat.dispatch_review_contract import (
    CoverageTargetRow,
    harvest_promoted_verdict_with_coverage,
    manifest_from_dict,
)
from agent_seat.review_evidence_record import (
    REVIEW_EVIDENCE_CONTENT_KIND,
    REVIEW_EVIDENCE_HANDLING,
    BugHuntEvidence,
    DutyObservation,
    EvidenceCoverageManifest,
    EvidenceFinding,
    Reproduction,
    ReviewEvidenceError,
    ReviewEvidenceRecord,
    evidence_coverage_from_dict,
    render_review_evidence,
    review_evidence_from_bytes,
    review_evidence_from_dict,
)

pytestmark = pytest.mark.offline
_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "review_evidence_record_v2.json"
)
_FORBIDDEN = re.compile(
    r"(?i)verdict|recommend|patch|edit|fix|suggest|approv|reject|block|severity|"
    r"criteri|accept|pass|fail|disposition|merit|judg|grade|score"
)
_LINE_PATTERNS = (
    CANONICAL_VERDICT_RE,
    VERDICT_LINE_RE,
    INDENTED_VERDICT_LINE_RE,
    STANDALONE_VERDICT_RE,
    GATE6_HEADING_VERDICT_RE,
    GATE6_BOLD_VERDICT_RE,
    G4_VERDICT_WITHHOLD_RE,
    ARCHIVE_VERDICT_RE,
)
_PINNED: dict[type, frozenset[str]] = {
    EvidenceCoverageManifest: frozenset(
        {
            "review_id",
            "policy_route",
            "reviewed_pin",
            "scope",
            "targets",
            "coverage_sidecar_uri",
            "coverage_sidecar_digest",
            "measurement_owner",
        }
    ),
    EvidenceFinding: frozenset(
        {"finding_id", "path", "line", "line_end", "quote", "observed", "reproduction"}
    ),
    Reproduction: frozenset({"kind", "ref", "observed"}),
    BugHuntEvidence: frozenset(
        {"runs", "edge_inputs", "parent_pin", "parent_comparison"}
    ),
    DutyObservation: frozenset({"action", "observed"}),
    ReviewEvidenceRecord: frozenset({"schema", "coverage", "findings", "bug_hunt"}),
    CoverageTargetRow: frozenset(
        {
            "target",
            "pin",
            "required_extent",
            "actual_reader",
            "actual_extent",
            "receipt_uri",
            "receipt_digest",
            "file_length",
            "tool_trace_ref",
        }
    ),
}


def _fixture() -> dict[str, Any]:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _walk_keys(obj: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        keys.update(obj)
        for v in obj.values():
            keys |= _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            keys |= _walk_keys(v)
    return keys


@pytest.mark.parametrize("case", _fixture()["valid"], ids=lambda c: c["id"])
def test_valid_round_trip(case: dict[str, Any]) -> None:
    p = case["payload"]
    rec = review_evidence_from_dict(p)
    assert rec.to_dict() == p
    assert (
        review_evidence_from_bytes(
            rec.canonical_json_bytes(), expected_digest=rec.digest()
        )
        == rec
    )
    cov = evidence_coverage_from_dict(p["coverage"])
    assert cov.to_dict() == p["coverage"]
    assert (
        cov.sidecar_digest() == hashlib.sha256(cov.canonical_json_bytes()).hexdigest()
    )
    if case["id"] == "V1":
        with pytest.raises(KeyError):
            manifest_from_dict(p["coverage"])


@pytest.mark.parametrize("case", _fixture()["invalid"], ids=lambda c: c["id"])
def test_invalid_refusal(case: dict[str, Any]) -> None:
    with pytest.raises(ReviewEvidenceError) as exc:
        review_evidence_from_dict(case["payload"])
    assert exc.value.code == case["code"]
    assert exc.value.field == case["field"]


@pytest.mark.parametrize(
    "data,code",
    [
        (b"not json", "not_json"),
        (b"[]", "not_json"),
        pytest.param(b"[" * 100000 + b"]" * 100000, "not_json", id="deep_nesting"),
        ("{}".encode("utf-16"), "not_json"),
        pytest.param(
            b"\xef\xbb\xbf"
            + json.dumps(
                _fixture()["valid"][0]["payload"], sort_keys=True, separators=(",", ":")
            ).encode("utf-8"),
            "not_json",
            id="bom_prefixed_v1",
        ),
    ],
)
def test_bytes_not_json(data: bytes, code: str) -> None:
    with pytest.raises(ReviewEvidenceError) as exc:
        review_evidence_from_bytes(data)
    assert exc.value.code == code


def test_bytes_non_canonical_and_digest_mismatch() -> None:
    p = _fixture()["valid"][0]["payload"]
    rec = review_evidence_from_dict(p)
    pretty = json.dumps(rec.to_dict(), indent=2, sort_keys=True).encode()
    with pytest.raises(ReviewEvidenceError) as exc:
        review_evidence_from_bytes(pretty)
    assert exc.value.code == "non_canonical_bytes"
    with pytest.raises(ReviewEvidenceError) as exc2:
        review_evidence_from_bytes(rec.canonical_json_bytes(), expected_digest="c" * 64)
    assert exc2.value.code == "digest_mismatch"


def test_schema_forbidden_names_and_pinned_fields() -> None:
    names = {f.name for cls in _PINNED for f in dataclasses.fields(cls)}  # type: ignore[arg-type]
    payload_keys = _walk_keys([c["payload"] for c in _fixture()["valid"]])
    for label in sorted(names | payload_keys):
        assert not _FORBIDDEN.search(label), label
    for cls, expected in _PINNED.items():
        got = frozenset(f.name for f in dataclasses.fields(cls))  # type: ignore[arg-type]
        assert got == expected


def test_finding_missing_fields_report_d2_order() -> None:
    """Two absent finding keys must error on the first missing in dataclass order."""
    payload = copy.deepcopy(_fixture()["valid"][0]["payload"])
    row = payload["findings"][0]
    del row["finding_id"]
    del row["path"]
    with pytest.raises(ReviewEvidenceError) as exc:
        review_evidence_from_dict(payload)
    assert exc.value.code == "missing_field"
    assert exc.value.field == "findings[0].finding_id"


def _edit(payload: dict[str, Any], path: tuple[Any, ...], value: object) -> None:
    for key in path[:-1]:
        payload = payload[key]
    payload[path[-1]] = value


_F0, _T0 = ("findings", 0), ("coverage", "targets", 0)


@pytest.mark.parametrize(
    "edits,field",
    [
        ([(_F0 + ("finding_id",), ""), (_F0 + ("line",), 0)], "findings[0].finding_id"),
        ([(_F0 + ("path",), ""), (_F0 + ("line_end",), 0)], "findings[0].path"),
        (
            [(_T0 + ("pin",), "A" * 40), (_T0 + ("actual_extent",), "most")],
            "coverage.targets[0].pin",
        ),
        (
            [(_T0 + ("target",), ""), (_T0 + ("receipt_uri",), 5)],
            "coverage.targets[0].target",
        ),
        (
            [(("coverage", "review_id"), ""), (("coverage", "scope"), [1])],
            "coverage.review_id",
        ),
        (
            [(("coverage", "reviewed_pin"), "A" * 40), (_T0 + ("pin",), "x")],
            "coverage.reviewed_pin",
        ),
    ],
)
def test_value_errors_follow_d2_order(
    edits: list[tuple[tuple[Any, ...], object]], field: str
) -> None:
    """With two bad values, the first one in D2 table order is reported."""
    payload = copy.deepcopy(_fixture()["valid"][0]["payload"])
    for path, value in edits:
        _edit(payload, path, value)
    with pytest.raises(ReviewEvidenceError) as exc:
        review_evidence_from_dict(payload)
    assert exc.value.field == field


def test_unknown_field_cases_cover_levels() -> None:
    fix = _fixture()
    for case_id in ("I1", "I2", "I3", "I4", "I5", "I6", "I7", "I8"):
        row = next(x for x in fix["invalid"] if x["id"] == case_id)
        with pytest.raises(ReviewEvidenceError) as exc:
            review_evidence_from_dict(row["payload"])
        assert exc.value.code == "unknown_field"


@pytest.mark.parametrize("case", _fixture()["valid"], ids=lambda c: c["id"])
def test_render_untrusted_line(case: dict[str, Any]) -> None:
    rec = review_evidence_from_dict(case["payload"])
    out = render_review_evidence(rec)
    assert "\n" not in out
    parsed = json.loads(out)
    assert set(parsed) == {"content_kind", "handling", "record", "record_digest"}
    assert parsed["content_kind"] == REVIEW_EVIDENCE_CONTENT_KIND
    assert parsed["handling"] == REVIEW_EVIDENCE_HANDLING
    assert parsed["record"] == rec.to_dict()
    assert parsed["record_digest"] == rec.digest()
    for pat in _LINE_PATTERNS:
        assert pat.search(out) is None
    assert VERDICT_TOKEN_RE.match(out.strip()) is None
    assert harvest_promoted_verdict_with_coverage(out) == (None, [])
    if case["id"] == "V5":
        raw = "\n".join(
            [
                case["payload"]["findings"][0]["quote"],
                case["payload"]["findings"][0]["observed"],
                case["payload"]["findings"][0]["reproduction"]["observed"],
                case["payload"]["bug_hunt"]["runs"][0]["action"],
            ]
        )
        assert VERDICT_LINE_RE.search(raw) is not None
