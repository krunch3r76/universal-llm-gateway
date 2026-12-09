"""Unit tests for result-evidence shared models and fleet schema emission."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from admission_common.result_evidence import (
    FLEET_COMPONENT_KEYS,
    ObservedFact,
    ResultEvidence,
    ResultEvidenceResult,
    UnknownFact,
    shared_component_schemas,
)

pytestmark = pytest.mark.offline

_FLEET_KEY_PATTERN = re.compile(r"^[A-Za-z0-9.-]+$")


class _FixtureMemberResult(ResultEvidenceResult):
    """Minimal conforming member result for fixture validation (AC1)."""


def _valid_observed_entry() -> dict[str, object]:
    return {
        "state": "observed",
        "value": True,
        "source": "test:surface",
        "as_of": "2026-12-09T00:00:00Z",
    }


def test_fleet_component_keys_match_pattern() -> None:
    for key in FLEET_COMPONENT_KEYS:
        assert _FLEET_KEY_PATTERN.fullmatch(key)


def test_shared_component_schemas_covers_fleet_keys() -> None:
    schemas = shared_component_schemas()
    assert set(schemas) == set(FLEET_COMPONENT_KEYS)
    for name, schema in schemas.items():
        assert isinstance(schema, dict)
        assert schema.get("title") == name or "properties" in schema


def test_fixture_ok_true_fails_validation() -> None:
    with pytest.raises(ValidationError):
        _FixtureMemberResult.model_validate({"ok": True})


def test_fixture_requested_and_observed_observed_fact_passes() -> None:
    payload = {
        "evidence": {
            "requested": {"member": "probe"},
            "observed": {"registered": _valid_observed_entry()},
        }
    }
    model = _FixtureMemberResult.model_validate(payload)
    assert model.evidence.requested == {"member": "probe"}
    fact = model.evidence.observed["registered"]
    assert isinstance(fact, ObservedFact)
    assert fact.source == "test:surface"


def test_fixture_unknown_fact_with_reason_passes() -> None:
    payload = {
        "evidence": {
            "requested": {},
            "observed": {
                "declaration_sha256": {
                    "state": "unknown",
                    "reason": "member_not_registered",
                }
            },
        }
    }
    model = _FixtureMemberResult.model_validate(payload)
    fact = model.evidence.observed["declaration_sha256"]
    assert isinstance(fact, UnknownFact)
    assert fact.reason == "member_not_registered"


def test_fixture_empty_observed_fails() -> None:
    with pytest.raises(ValidationError):
        ResultEvidence.model_validate({"requested": {}, "observed": {}})


def test_fixture_unknown_fact_with_value_fails() -> None:
    with pytest.raises(ValidationError):
        UnknownFact.model_validate(
            {
                "state": "unknown",
                "reason": "x",
                "value": 1,
            }
        )


def test_fixture_observed_fact_without_source_fails() -> None:
    with pytest.raises(ValidationError):
        ObservedFact.model_validate(
            {
                "state": "observed",
                "value": 1,
                "as_of": "2026-12-09T00:00:00Z",
            }
        )


def test_fixture_observed_fact_empty_source_fails() -> None:
    with pytest.raises(ValidationError):
        ObservedFact.model_validate(
            {
                "state": "observed",
                "value": 1,
                "source": "",
                "as_of": "2026-12-09T00:00:00Z",
            }
        )


def test_fixture_authority_outside_authority_class_fails() -> None:
    with pytest.raises(ValidationError):
        ObservedFact.model_validate(
            {
                "state": "observed",
                "value": 1,
                "source": "test:surface",
                "as_of": "2026-12-09T00:00:00Z",
                "authority": "not_a_real_authority",
            }
        )


def test_models_forbid_extra_keys() -> None:
    with pytest.raises(ValidationError):
        ObservedFact.model_validate(
            {
                "state": "observed",
                "value": 1,
                "source": "x",
                "as_of": "t",
                "scope": "forbidden",
            }
        )


def test_result_evidence_result_subclass_may_add_fields() -> None:
    class _ExtendedResult(ResultEvidenceResult):
        detail: str

    model = _ExtendedResult.model_validate(
        {
            "evidence": {
                "requested": {},
                "observed": {"k": _valid_observed_entry()},
            },
            "detail": "ok",
        }
    )
    assert model.detail == "ok"
