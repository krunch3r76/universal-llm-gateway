"""Assertion quality enforcement — v2.4 validation middleware.

Computes quality_score on ingest and enforces provenance/temporal rules.
Called from the create_assertion handler before INSERT.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import AssertionCreate

from .models._shared import STAGING_PREFIXES, uri_first_segment_is_staging

_DATE_PATTERN = re.compile(
    r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b"
    r"|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{1,2},?\s+\d{4}\b"
    r"|\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{4}\b",
    re.IGNORECASE,
)

_SOURCED_TYPES = frozenset({"quotation", "compression"})
_THREAD_COMPRESSION_TYPES = frozenset({"thread_compression"})
_OBSERVATION_TYPES = frozenset(
    {"agent_observation", "direct_observation", "user_statement"}
)
_STATEMENT_RELAXED_DATE_TYPES = frozenset({"user_statement", "commitment"})

# Taxonomy surfaced in 422 bodies so failed writes carry the full valid set
# + per-type co-requirements inline. Symmetric with /edges 422 valid_types.
DERIVATION_TYPE_TAXONOMY: dict[str, dict[str, object]] = {
    "inference": {
        "description": "agent synthesis from prior context or reasoning chain",
        "requires": [],
    },
    "user_statement": {
        "description": "claim the user told you directly in conversation",
        "requires": [],
    },
    "agent_observation": {
        "description": "direct observation from tool output or runtime behavior",
        "requires": [],
    },
    "direct_observation": {
        "description": "structural/deterministic read (schema, filesystem, config)",
        "requires": [],
    },
    "compression": {
        "description": "compressed from ingested document chunks",
        "requires": ["chunk_id", "evidence_uris"],
    },
    "thread_compression": {
        "description": "thread compaction summary from workspace turn artifacts",
        "requires": ["evidence_uris"],
    },
    "quotation": {
        "description": "verbatim quote from an ingested document chunk",
        "requires": ["chunk_id", "evidence_uris"],
    },
    "commitment": {
        "description": "promise or commitment made by an agent or user",
        "requires": [],
    },
    "stated": {
        "description": "stated claim (less structured than user_statement)",
        "requires": [],
    },
    "other": {
        "description": "none of the above — reasoning_summary strongly recommended",
        "requires": [],
    },
}


@dataclass
class ValidationDiagnostic:
    field: str
    message: str
    # Discriminator for the downstream `_next` hint logic — staging vs auditor
    # warnings should produce different hints. Default "staging" preserves the
    # historical category of every diagnostic this module emitted before the
    # auditor-validatability checks landed.
    category: str = "staging"


@dataclass
class ValidationResult:
    quality_score: float
    hard_reject: list[ValidationDiagnostic] = field(default_factory=list)
    warnings: list[ValidationDiagnostic] = field(default_factory=list)
    route_to_staging: bool = False

    @property
    def rejected(self) -> bool:
        return len(self.hard_reject) > 0


def _has_date_pattern(text: str) -> bool:
    return bool(_DATE_PATTERN.search(text))


# Matter scopes (Fable dd1858ae Q5): assert create must carry valid_from XOR
# attributes.valid_from_unknown_reason — no silent defaulting from claim text.
_VALID_FROM_UNKNOWN_REASON_ATTR = "valid_from_unknown_reason"

_MATTER_VALID_FROM_SCOPES = (
    "account:chase-mortgage-8787",
    "case:chase-escrow-flintridge-2026",
    "case:boe19p-flintridge-appeal-2026",
)


def matter_valid_from_scopes() -> tuple[str, ...]:
    """Matter hubs whose assertions carry the valid_from XOR unknown-reason gate."""
    return _MATTER_VALID_FROM_SCOPES


def entity_in_matter_valid_from_scope(entity_id: str) -> bool:
    """True when entity_id is a matter hub or a direct child under one."""
    for scope in _MATTER_VALID_FROM_SCOPES:
        if entity_id == scope or entity_id.startswith(f"{scope}/"):
            return True
    return False


def _has_valid_from(valid_from: str | None) -> bool:
    return bool(valid_from and valid_from.strip())


def _parse_assertion_calendar_date(raw: str) -> date | None:
    """Parse YYYY-MM-DD or ISO datetime prefix from assertion date fields."""
    text = raw.strip()
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _claim_observed_date_mismatch(
    valid_from: str | None,
    observed_at: str | None,
    derivation_type: str | None = None,
) -> bool:
    """True when valid_from and observed_at calendar dates exceed allowed slack.

    user_statement and commitment reject only when valid_from is more than one
    calendar day after observed_at so late-recorded rulings keep the true claim
    date; other types reject a symmetric >1 calendar day skew in either direction.
    """
    if not _has_valid_from(valid_from) or not observed_at:
        return False
    claim_date = _parse_assertion_calendar_date(valid_from)
    observed_date = _parse_assertion_calendar_date(observed_at)
    if claim_date is None or observed_date is None:
        return False
    claim_minus_observed_days = (claim_date - observed_date).days
    if derivation_type in _STATEMENT_RELAXED_DATE_TYPES:
        return claim_minus_observed_days > 1
    return abs(claim_minus_observed_days) > 1


def _valid_from_unknown_reason(attributes: dict[str, object] | None) -> str | None:
    if not attributes:
        return None
    raw = attributes.get(_VALID_FROM_UNKNOWN_REASON_ATTR)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raw = str(raw)
    stripped = raw.strip()
    return stripped or None


def _check_matter_valid_from_gate(
    entity_id: str,
    valid_from: str | None,
    attributes: dict[str, object] | None,
) -> ValidationDiagnostic | None:
    if not entity_in_matter_valid_from_scope(entity_id):
        return None

    has_vf = _has_valid_from(valid_from)
    attrs = attributes or {}
    unknown_reason = _valid_from_unknown_reason(attributes)
    has_unknown_key = _VALID_FROM_UNKNOWN_REASON_ATTR in attrs

    if has_vf and unknown_reason is not None:
        return ValidationDiagnostic(
            field="valid_from",
            message=(
                "Matter-scoped assertions require valid_from XOR "
                "attributes.valid_from_unknown_reason — do not set both."
            ),
        )
    if has_vf and has_unknown_key and unknown_reason is None:
        return ValidationDiagnostic(
            field="valid_from_unknown_reason",
            message=(
                "valid_from_unknown_reason must be a non-empty string when "
                "present alongside valid_from on matter-scoped assertions."
            ),
        )
    if has_vf or unknown_reason is not None:
        return None
    if has_unknown_key:
        return ValidationDiagnostic(
            field="valid_from_unknown_reason",
            message=(
                "valid_from_unknown_reason must be a non-empty string when "
                "valid_from is absent on matter-scoped assertions."
            ),
        )
    return ValidationDiagnostic(
        field="valid_from",
        message=(
            "Matter-scoped assertions require valid_from or "
            "attributes.valid_from_unknown_reason explaining why valid_from "
            "is unknown."
        ),
    )


def compute_quality_score(body: AssertionCreate) -> float:
    """Compute assertion quality score (0.0–1.0).

    Weighting: 40% provenance, 30% temporal, 30% reasoning.
    """
    provenance = 0.0
    if body.derivation_type:
        provenance += 0.4
    if body.chunk_id is not None:
        provenance += 0.3
    if body.evidence_uris:
        provenance += 0.3

    temporal = 0.0
    has_dates = _has_date_pattern(body.claim)
    if body.valid_from:
        temporal += 0.5
    elif not has_dates:
        temporal += 0.5
    if body.observed_at:
        temporal += 0.5

    reasoning = 0.0
    if body.reasoning_summary:
        reasoning += 0.5
    if body.evidence and len(body.evidence) > 10:
        reasoning += 0.5

    return round(0.4 * provenance + 0.3 * temporal + 0.3 * reasoning, 3)


def validate_assertion(body: AssertionCreate) -> ValidationResult:
    """Validate an assertion against v2.4 quality rules.

    Hard rejects return specific diagnostics. Warnings route to staging.
    Agent observations (observe/friction tools) get relaxed validation —
    they skip chunk/evidence_uris requirements and auto-default observed_at.
    """
    is_observation = body.derivation_type in _OBSERVATION_TYPES
    in_matter_scope = entity_in_matter_valid_from_scope(body.entity_id)
    unknown_reason = _valid_from_unknown_reason(body.attributes)
    score = compute_quality_score(body)
    if is_observation and score < 0.7:
        score = max(score, 0.7)
    result = ValidationResult(quality_score=score)

    matter_vf_diag = _check_matter_valid_from_gate(
        body.entity_id, body.valid_from, body.attributes
    )
    if matter_vf_diag is not None:
        result.hard_reject.append(matter_vf_diag)

    if not body.derivation_type:
        result.hard_reject.append(
            ValidationDiagnostic(
                field="derivation_type",
                message="derivation_type is required — specify how this claim was derived. "
                "Types that require chunk_id + evidence_uris: quotation, compression. "
                "Types that do NOT require chunk_id (session/observation sources): "
                "user_statement, agent_observation, direct_observation, inference, "
                "commitment, stated, other.",
            )
        )

    if body.derivation_type in _THREAD_COMPRESSION_TYPES:
        if not body.evidence_uris:
            result.hard_reject.append(
                ValidationDiagnostic(
                    field="evidence_uris",
                    message="derivation_type='thread_compression' requires non-empty "
                    "evidence_uris linking workspace turn artifacts",
                )
            )
        if body.chunk_id is not None:
            result.hard_reject.append(
                ValidationDiagnostic(
                    field="chunk_id",
                    message="derivation_type='thread_compression' must not set chunk_id "
                    "(document-ingestion chunk semantics are for compression/quotation)",
                )
            )

    if body.derivation_type in _SOURCED_TYPES:
        if body.chunk_id is None:
            result.hard_reject.append(
                ValidationDiagnostic(
                    field="chunk_id",
                    message=f"derivation_type={body.derivation_type!r} requires chunk_id — "
                    "chunk_id is the RAG-deterministic ID of the form "
                    "'{content_hash_prefix}-{i}'. For session-originated claims: "
                    "use 'inference' for agent synthesis from prior context, or "
                    "'user_statement' for claims the user told you directly.",
                )
            )
        if not body.evidence_uris:
            result.hard_reject.append(
                ValidationDiagnostic(
                    field="evidence_uris",
                    message=f"derivation_type={body.derivation_type!r} requires non-empty "
                    "evidence_uris linking back to the source document",
                )
            )

    temporal_unknown_documented = in_matter_scope and unknown_reason is not None
    if (
        _has_date_pattern(body.claim)
        and not _has_valid_from(body.valid_from)
        and not is_observation
        and not temporal_unknown_documented
    ):
        result.hard_reject.append(
            ValidationDiagnostic(
                field="valid_from",
                message="Claim contains date patterns but valid_from is absent — "
                "set valid_from to the date the claimed fact became true",
            )
        )

    if not body.observed_at and not is_observation:
        result.hard_reject.append(
            ValidationDiagnostic(
                field="observed_at",
                message="observed_at is required — when was this fact observed or recorded?",
            )
        )

    if _claim_observed_date_mismatch(
        body.valid_from, body.observed_at, body.derivation_type
    ):
        if body.derivation_type in _STATEMENT_RELAXED_DATE_TYPES:
            date_message = (
                "valid_from is >1 calendar day after observed_at — "
                "a statement cannot be recorded before it is made"
            )
        else:
            date_message = (
                "observed_at is >1 calendar day from valid_from — "
                "align claim date with when the fact was observed or recorded"
            )
        result.hard_reject.append(
            ValidationDiagnostic(
                field="observed_at",
                message=date_message,
            )
        )

    if not body.reasoning_summary:
        if body.derivation_type not in _OBSERVATION_TYPES:
            result.warnings.append(
                ValidationDiagnostic(
                    field="reasoning_summary",
                    message="reasoning_summary absent — especially important for inference-type assertions",
                )
            )
            result.route_to_staging = True

    if score < 0.7:
        result.route_to_staging = True

    return result


# ---------------------------------------------------------------------------
# Auditor-validatability warnings (Checks 1–3)
# ---------------------------------------------------------------------------

# ∀ quoted string ≥15 chars: any of standard quote styles counts as verbatim.
# Five alternatives: ASCII double, ASCII single, Unicode curly double
# (U+201C/U+201D), French guillemets, Unicode curly single (U+2018/U+2019).
# {15,} matches the spec threshold literally — a 14-char quoted span should
# not satisfy the auditor's verbatim requirement.
_VERBATIM_RE = re.compile(
    r'"[^"]{15,}"'
    r"|\'[^\']{15,}\'"
    r"|\u201c[^\u201d]{15,}\u201d"
    r"|«[^»]{15,}»"
    r"|\u2018[^\u2019]{15,}\u2019"
)

# derivation types where we expect verbatim source text in the claim
_VERBATIM_EXPECTED_TYPES = frozenset(
    {"direct_observation", "quotation", "agent_observation"}
)

_AUDITOR_SKILL_REF = (
    "See agent_skill:auditor-validatable-confidence for full discipline."
)


def check_confirmed_validatability(
    confidence: str,
    evidence_uris: list[str] | None,
    derivation_type: str | None,
    claim: str,
    acknowledge_audit_gaps: list[str] | None = None,
) -> list[dict[str, str]]:
    """Advisory auditor-validatability checks for confidence='confirmed' assertions.

    Symmetric to the existing chunk_id sourced-but-unchunked warning — same
    response surface (validation_warnings), advisory only, never rejects.
    Returns [] when confidence is not 'confirmed' or all checks pass.

    acknowledge_audit_gaps: pass one or more of ['no_evidence_uris',
    'inference_confirmed', 'no_verbatim'] to suppress the corresponding check
    when the agent has documented intent (e.g. structural claim, already
    confirmed by other means). Suppression is explicit — never silent.

    Operationalises Kaywan's auditor-validatability principle (assertion 9715
    on document:entity-backed-claim-provenance-v1): whatever entity you
    designate confirmed, an independent auditor (LLM) should be able to
    validate it from the entity card alone.
    """
    if confidence != "confirmed":
        return []

    ack = set(acknowledge_audit_gaps or [])
    warnings: list[dict[str, str]] = []

    # Check 1 — confirmed + no evidence_uris
    if not evidence_uris and "no_evidence_uris" not in ack:
        warnings.append(
            {
                "field": "evidence_uris",
                "category": "auditor",
                "message": (
                    "confidence:confirmed assertion has no evidence_uris — auditor cannot "
                    "independently verify; add a URI or downgrade to believed. "
                    "Pass acknowledge_audit_gaps=['no_evidence_uris'] to suppress. "
                    + _AUDITOR_SKILL_REF
                ),
            }
        )

    # Check 2 — confirmed + inference derivation_type
    if derivation_type == "inference" and "inference_confirmed" not in ack:
        warnings.append(
            {
                "field": "derivation_type",
                "category": "auditor",
                "message": (
                    "confidence:confirmed with derivation_type:inference is unusual — "
                    "inference typically supports believed/suspected. If this is "
                    "direct_observation or agent_observation, fix derivation_type. "
                    "If genuinely inferential, downgrade confidence to believed. "
                    "Pass acknowledge_audit_gaps=['inference_confirmed'] to suppress. "
                    + _AUDITOR_SKILL_REF
                ),
            }
        )

    # Check 3 — confirmed + verbatim-expected type + evidence present + no quoted string
    if (
        derivation_type in _VERBATIM_EXPECTED_TYPES
        and evidence_uris
        and "no_verbatim" not in ack
        and not _VERBATIM_RE.search(claim)
    ):
        warnings.append(
            {
                "field": "claim",
                "category": "auditor",
                "message": (
                    "confidence:confirmed claim has no embedded verbatim quote ≥15 chars; "
                    "auditor needs the literal source text to verify against evidence_uris. "
                    "Embed the quote in quote marks, or downgrade, or pass "
                    "acknowledge_audit_gaps=['no_verbatim'] for structural claims. "
                    + _AUDITOR_SKILL_REF
                ),
            }
        )

    return warnings


# ---------------------------------------------------------------------------
# Claim-brevity advisory (friction 16982 — brief-claim + sidecar pattern)
# ---------------------------------------------------------------------------

# Soft cap on inline claim length. Above this, the assertion is shaped like a
# document, not an index entry — the body belongs in a Cortex sidecar with the
# claim reduced to a one/two-sentence summary + evidence_uris pointing at it.
_CLAIM_BREVITY_THRESHOLD = 300


def check_claim_brevity(
    claim: str,
    evidence_uris: list[str] | None,
    entity_id: str | None = None,
    acknowledge_audit_gaps: list[str] | None = None,
) -> list[dict[str, str]]:
    """Advisory check: long inline claim with no sidecar (friction 16982).

    Mirrors the existing reasoning_summary / auditor warning surface — appended
    to validation_warnings, advisory only, never rejects and never routes to
    staging. Fires only when the claim exceeds the brevity threshold AND no
    evidence_uris point at a sidecar: a long claim that already references a
    sidecar via evidence_uris is the desired shape, not a violation.

    Suppressed for ``service:`` entities whose claims begin with ``[`` (friction
    observation pattern) — these entities are consumed by LLM ranking pipelines
    (ranking pipelines, etc.) that use the full claim text for matching. Shortening
    those claims would degrade ranking quality rather than improve it (#20155).

    Per-assert opt-out: pass ``acknowledge_audit_gaps=['long_claim_beneficial']``
    when the caller has a documented reason to keep the claim verbose (e.g. the
    claim body directly feeds an LLM ranking or retrieval pipeline).

    The brief-claim + sidecar pattern (analogous to the agent-bus brief-body
    convention): keep the claim to a one/two-sentence index entry; move prose,
    code blocks, and numbered detail into a Cortex sidecar referenced by
    evidence_uris. Long claims inflate context on every entity_get, search hit,
    and boot-card surface permanently. See agent_skill:cortex-orientation.
    """
    if len(claim) <= _CLAIM_BREVITY_THRESHOLD or evidence_uris:
        return []

    # Context-sensitive suppression: service: entities with friction-style claims
    # feed LLM ranking pipelines where claim verbosity improves matching quality.
    if (
        entity_id
        and entity_id.startswith("service:")
        and claim.lstrip().startswith("[")
    ):
        return []

    # Per-assert opt-out via acknowledge_audit_gaps.
    ack = set(acknowledge_audit_gaps or [])
    if "long_claim_beneficial" in ack:
        return []

    return [
        {
            "field": "claim",
            "category": "brevity",
            "message": (
                f"claim is {len(claim)} chars (>{_CLAIM_BREVITY_THRESHOLD}) with no "
                "evidence_uris — long inline claims inflate context on every "
                "entity_get, search hit, and boot-card surface permanently. "
                "Shorten the claim to a one/two-sentence summary, move the detail "
                "to a Cortex sidecar, and set evidence_uris to point at it "
                "(brief-claim + sidecar pattern). To suppress when verbosity is "
                "intentional, pass acknowledge_audit_gaps=['long_claim_beneficial']. "
                "See agent_skill:cortex-orientation."
            ),
        }
    ]


# ---------------------------------------------------------------------------
# Provenance detectors B, C-attrs, D2 (frictions 20334/20345; arc 20559)
# ---------------------------------------------------------------------------

_PROVENANCE_ATTR_KEYS = frozenset(
    {
        "moved_from",
        "source_ref",
        "source_path",
        "original_path",
        "imported_from",
        "artifact_uri",
        "evidence_uri",
        "evidence_uris",
        "derived_from",
        "packet_path",
        "provenance",
        "source_uri",
    }
)

_CHUNK_LOCALITY_TYPES = frozenset({"direct_observation", "other"})

_BLOCKQUOTE_RE = re.compile(r"^>\s*(.+)$", re.MULTILINE)

_PATH_URI_IN_QUOTE_RE = re.compile(r"[/\\]|://")
_SLUG_OR_CONFIG_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]*$")
_TITLE_CASE_LABEL_RE = re.compile(r"^[A-Z][a-z]+(?: [A-Z][a-z]+){0,4}$")


def _uri_path(uri: str) -> str:
    path = uri.strip()
    lower = path.lower()
    for prefix in ("files://", "cortex://", "ws://", "workspaces://"):
        if lower.startswith(prefix):
            path = path[len(prefix) :]
            break
    return path.split("?", 1)[0].lstrip("/").lower()


def _path_stem(path: str) -> str:
    base = path.rsplit("/", 1)[-1]
    if "." in base:
        return base.rsplit(".", 1)[0]
    return base


def _is_extract_shaped_uri(uri: str, all_uris: list[str]) -> bool:
    path = _uri_path(uri)
    if not path:
        return False
    if path.endswith((".md", ".txt")) or ".extract." in path:
        return True
    stem = _path_stem(path)
    for other in all_uris:
        if other == uri:
            continue
        other_path = _uri_path(other)
        if other_path.endswith(".pdf") and _path_stem(other_path) == stem:
            return True
    return False


def _is_primary_shaped_uri(uri: str) -> bool:
    raw = uri.strip()
    if raw.lower().startswith(("http://", "https://")):
        return True
    path = _uri_path(uri)
    if path.endswith(".pdf"):
        return True
    if path.startswith("documents/") and not path.endswith((".md", ".txt")):
        if ".extract." not in path:
            return True
    return False


def check_derived_extract_primary(
    evidence_uris: list[str] | None,
) -> list[dict[str, str]]:
    """Advisory B: derived-extract URI precedes a primary-shaped URI in evidence_uris."""
    if not evidence_uris or len(evidence_uris) < 2:
        return []

    for index, uri in enumerate(evidence_uris):
        if not _is_extract_shaped_uri(uri, evidence_uris):
            continue
        for later in evidence_uris[index + 1 :]:
            if _is_primary_shaped_uri(later):
                return [
                    {
                        "field": "evidence_uris",
                        "category": "provenance",
                        "message": (
                            "possible ordering inversion: a derived-extract-shaped "
                            f"evidence URI ({uri!r}) precedes a primary-shaped URI "
                            f"({later!r}). If the primary source supports the claim, "
                            "cite it first or mark the extract as secondary provenance."
                        ),
                    }
                ]
    return []


def _quote_span_inner(span: str) -> str:
    inner = span.strip()
    for delim in ('"', "'", "\u201c", "\u201d", "\u2018", "\u2019", "«", "»"):
        inner = inner.strip(delim)
    return inner.strip()


def _substantive_quotes_in_claim(claim: str) -> list[str]:
    spans: list[str] = []
    for match in _VERBATIM_RE.finditer(claim):
        spans.append(match.group())
    for match in _BLOCKQUOTE_RE.finditer(claim):
        content = match.group(1).strip()
        if len(content) >= 15:
            spans.append(content)
    return spans


def _suppress_chunk_locality_quote(span: str) -> bool:
    inner = _quote_span_inner(span)
    if len(inner) < 15:
        return True
    if _PATH_URI_IN_QUOTE_RE.search(inner):
        return True
    if _SLUG_OR_CONFIG_KEY_RE.match(inner):
        return True
    if _TITLE_CASE_LABEL_RE.match(inner) and len(inner) < 80:
        return True
    return False


def _is_ingestable_doc_uri(uri: str) -> bool:
    lower = uri.strip().lower()
    if lower.startswith("cortex://chunk/"):
        return True
    path = _uri_path(uri)
    if path.endswith(".pdf"):
        return True
    return path.startswith("documents/")


def check_chunk_locality(
    derivation_type: str | None,
    claim: str,
    evidence_uris: list[str] | None,
    chunk_id: str | None,
) -> list[dict[str, str]]:
    """Advisory D2: likely document quote without chunk_id on non-chunk derivation."""
    if chunk_id is not None:
        return []
    if derivation_type not in _CHUNK_LOCALITY_TYPES:
        return []
    if not evidence_uris:
        return []
    if not any(_is_ingestable_doc_uri(uri) for uri in evidence_uris):
        return []

    quotes = _substantive_quotes_in_claim(claim)
    if not quotes:
        return []
    if all(_suppress_chunk_locality_quote(q) for q in quotes):
        return []

    return [
        {
            "field": "chunk_id",
            "category": "provenance",
            "message": (
                "chunk_locality_missing: claim contains a substantial quoted span and "
                "cites an ingestable document, but has no chunk_id. If the quote "
                "comes from that document, use derivation_type=quotation and attach a "
                "chunk locator; if the quote was observed elsewhere, clarify provenance."
            ),
        }
    ]


def _value_cites_staging(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, list):
        return any(_value_cites_staging(item) for item in value)
    if isinstance(value, dict):
        return any(_value_cites_staging(item) for item in value.values())
    if not isinstance(value, str):
        value = str(value)
    return uri_first_segment_is_staging(value)


def check_provenance_staging_attrs(
    attributes: dict[str, object] | None,
) -> list[dict[str, str]]:
    """Advisory C-attrs: targeted provenance attribute keys cite staging paths."""
    if not attributes:
        return []

    warnings: list[dict[str, str]] = []
    for key in _PROVENANCE_ATTR_KEYS:
        if key not in attributes:
            continue
        if _value_cites_staging(attributes[key]):
            warnings.append(
                {
                    "field": key,
                    "category": "provenance",
                    "message": (
                        f"attribute {key!r} cites a staging path ({', '.join(sorted(STAGING_PREFIXES))}) "
                        "— move content to permanent storage and update provenance."
                    ),
                }
            )
    return warnings
