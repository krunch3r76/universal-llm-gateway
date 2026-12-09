"""Apply harvested review verdict evidence onto ImplementSpec review_attestation."""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent_seat.dispatch_review_contract import harvest_promoted_verdict_with_coverage

from implement_admission.routing import normalize_author_family
from implement_admission.spec import (
    ImplementSpec,
    ReviewAttestation,
    implement_spec_hash,
)

_VERDICT_TOKEN_RE = re.compile(r"^VERDICT:\s*(\S+)")
_HEAD_HASH_RE = re.compile(r"\bhead=([0-9a-f]{40})\b", re.IGNORECASE)
_READ_SHA_RE = re.compile(
    r"\b(?:read_sha256|sha256)=([0-9a-f]{64})\b", re.IGNORECASE
)


@dataclass(frozen=True, slots=True)
class ReviewEvidence:
    """Caller-observed review facts — no bus I/O in this module."""

    body: str
    reviewer_seat_or_family: str | None = None
    artifact_uri: str | None = None
    reviewed_hash: str | None = None
    review_execution_id: str | None = None


def _bare_hash(value: str | None) -> str | None:
    if not value or not str(value).strip():
        return None
    token = str(value).strip().lower()
    if token.startswith("sha256:"):
        token = token.removeprefix("sha256:")
    if len(token) not in {40, 64} or any(
        ch not in "0123456789abcdef" for ch in token
    ):
        return None
    return token


def _hashes_from_verdict_line(verdict_line: str) -> set[str]:
    out: set[str] = set()
    head = _HEAD_HASH_RE.search(verdict_line)
    if head:
        out.add(head.group(1).lower())
    for match in _READ_SHA_RE.finditer(verdict_line):
        out.add(match.group(1).lower())
    return out


def _expected_review_hashes(
    spec: ImplementSpec, evidence: ReviewEvidence
) -> set[str]:
    expected: set[str] = set()
    content = spec.source.source_version.content_hash
    bare = _bare_hash(content)
    if bare:
        expected.add(bare)
    reviewed = _bare_hash(evidence.reviewed_hash)
    if reviewed:
        expected.add(reviewed)
    return expected


def _disposition_from_verdict_token(token: str) -> str | None:
    upper = token.upper()
    if upper == "APPROVE":
        return "pass"
    if upper == "APPROVE-WITH-CHANGES":
        return "pass_with_conditions"
    if upper in {"REQUEST_CHANGES", "REJECT"}:
        return "blocked"
    return None


def _certifying_disposition(
    att: ReviewAttestation,
    base_disposition: str,
) -> str:
    if base_disposition not in {"pass", "pass_with_conditions"}:
        return base_disposition
    author = att.author_family
    reviewer = att.reviewer_family
    if author == "unknown" or reviewer in {None, "unknown"}:
        return "pending"
    if author == reviewer:
        return "pending"
    return base_disposition


def apply_review_attestation_evidence(
    spec: ImplementSpec,
    *,
    evidence: ReviewEvidence | None,
) -> ImplementSpec:
    """Stamp review_attestation when caller supplies a matching verdict."""
    if evidence is None or not evidence.body.strip():
        return spec

    att = spec.provenance.review_attestation
    if att is None:
        return spec

    verdict_line, _coverage = harvest_promoted_verdict_with_coverage(evidence.body)
    if verdict_line is None:
        return spec

    token_match = _VERDICT_TOKEN_RE.match(verdict_line.strip())
    if token_match is None:
        return spec
    base_disposition = _disposition_from_verdict_token(token_match.group(1))
    if base_disposition is None:
        return spec

    verdict_hashes = _hashes_from_verdict_line(verdict_line)
    expected_hashes = _expected_review_hashes(spec, evidence)
    if not expected_hashes or not verdict_hashes or not verdict_hashes & expected_hashes:
        return spec

    matched_hash = sorted(verdict_hashes & expected_hashes)[0]
    bound_spec_hash = implement_spec_hash(spec)
    reviewer_family = normalize_author_family(evidence.reviewer_seat_or_family)
    artifact_uri = evidence.artifact_uri
    if artifact_uri:
        review_uri = f"{artifact_uri}#sha256={matched_hash}"
    else:
        review_uri = f"sha256:{matched_hash}"

    updated_att = att.model_copy(
        update={
            "reviewer_family": reviewer_family,
            "review_execution_id": evidence.review_execution_id,
            "review_artifact_uri": review_uri,
            "spec_hash": bound_spec_hash,
            "disposition": _certifying_disposition(
                att.model_copy(update={"reviewer_family": reviewer_family}),
                base_disposition,
            ),
        }
    )
    return spec.model_copy(
        update={
            "provenance": spec.provenance.model_copy(
                update={"review_attestation": updated_att}
            )
        }
    )


__all__ = ["ReviewEvidence", "apply_review_attestation_evidence"]
