"""Review-by-kind spawn/admit policy (Gap 5) — one default, named second-review triggers."""

from __future__ import annotations

import re

from agent_seat.dispatch_review_contract import harvest_promoted_verdict_with_coverage
from implement_admission.routing import classify_risk_tier
from implement_admission.spec import ImplementSpec

# Finite wire-surface prefix list (core §4 second-review trigger).
IMPLEMENTATION_REVIEW_WIRE_CONTRACT_PREFIXES: tuple[str, ...] = (
    "services/universal-stargate/systems/frontier_consult/",
    "pipelines/team_dispatch_admit/",
    "config/mcp/canonical.yaml",
)

_AUTH_PATH_TOKENS = frozenset({"auth", "credential", "security"})
_COVERAGE_GAP_MEASUREMENT_RE = re.compile(
    r"(?im)^measurement_owner\s*[:=]",
)
_COVERAGE_GAP_EXTENT_RE = re.compile(
    r"(?im)actual_extent\s*=\s*(partial|unread|unverified)\b",
)
_COVERAGE_GAP_BLOCKING_RE = re.compile(
    r"(?im)blocking_findings\s*:\s*\S+",
)


def auth_path_trigger_observed(
    *,
    packet_text: str | None,
    files_expected: list[str] | None,
    spec: ImplementSpec | None = None,
) -> bool:
    """Reuse critical-tier auth/credential signals without forking classify_risk_tier."""
    if spec is not None and classify_risk_tier(spec) == "critical":
        haystack = " ".join(
            [
                spec.intent.summary,
                spec.intent.description or "",
                " ".join(spec.scope.files_expected),
                " ".join(spec.acceptance.criteria),
            ]
        ).lower()
        if any(f" {tok} " in f" {haystack} " for tok in _AUTH_PATH_TOKENS):
            return True
    text = (packet_text or "").lower()
    if any(tok in text for tok in _AUTH_PATH_TOKENS):
        return True
    for path in files_expected or []:
        lowered = path.lower()
        if any(tok in lowered for tok in _AUTH_PATH_TOKENS):
            return True
    return False


def wire_contract_trigger_observed(files_expected: list[str] | None) -> bool:
    if not files_expected:
        return False
    for path in files_expected:
        for prefix in IMPLEMENTATION_REVIEW_WIRE_CONTRACT_PREFIXES:
            if path.startswith(prefix):
                return True
    return False


def coverage_gap_trigger_observed(review_body: str | None) -> bool:
    if not review_body or not review_body.strip():
        return False
    if _COVERAGE_GAP_MEASUREMENT_RE.search(review_body):
        return True
    if _COVERAGE_GAP_BLOCKING_RE.search(review_body) and _COVERAGE_GAP_EXTENT_RE.search(
        review_body
    ):
        return True
    return False


def named_second_review_trigger_observed(
    *,
    packet_text: str | None,
    files_expected: list[str] | None,
    prior_review_body: str | None,
    spec: ImplementSpec | None = None,
) -> bool:
    if auth_path_trigger_observed(
        packet_text=packet_text, files_expected=files_expected, spec=spec
    ):
        return True
    if wire_contract_trigger_observed(files_expected):
        return True
    if coverage_gap_trigger_observed(prior_review_body):
        return True
    return False


def prior_review_has_harvested_verdict(review_body: str | None) -> bool:
    if not review_body:
        return False
    verdict_line, _ = harvest_promoted_verdict_with_coverage(review_body)
    return verdict_line is not None


def should_refuse_second_implementation_review(
    *,
    packet_text: str | None,
    files_expected: list[str] | None,
    commit_head: str | None,
    prior_review_body: str | None,
    prior_review_head: str | None,
    spec: ImplementSpec | None = None,
) -> bool:
    """Refuse when same head already has a verdict and no named trigger fires."""
    if not commit_head or not prior_review_has_harvested_verdict(prior_review_body):
        return False
    if prior_review_head and prior_review_head.lower() != commit_head.lower():
        return False
    return not named_second_review_trigger_observed(
        packet_text=packet_text,
        files_expected=files_expected,
        prior_review_body=prior_review_body,
        spec=spec,
    )


__all__ = [
    "IMPLEMENTATION_REVIEW_WIRE_CONTRACT_PREFIXES",
    "auth_path_trigger_observed",
    "coverage_gap_trigger_observed",
    "named_second_review_trigger_observed",
    "prior_review_has_harvested_verdict",
    "should_refuse_second_implementation_review",
    "wire_contract_trigger_observed",
]
