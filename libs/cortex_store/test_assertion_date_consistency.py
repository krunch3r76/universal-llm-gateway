"""Tests for claim-date vs observed_at consistency (audit 2026-08-05 §C1)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException, status

from cortex_store.assertion_quality import validate_assertion
from cortex_store.models import AssertionCreate
from cortex_store.routes.assertions import _create_assertion_impl


def test_validate_allows_user_statement_valid_from_far_before_observed_at() -> None:
    """Relaxed guard: user_statement may record a ruling days/weeks after valid_from."""
    body = AssertionCreate(
        entity_id="account:chase-mortgage-8787",
        claim="Chase call occurred 2026-08-03 evening with the rep.",
        confidence="confirmed",
        evidence="unit test",
        derivation_type="user_statement",
        valid_from="2026-08-03",
        observed_at="2026-08-05T16:45:09Z",
    )
    result = validate_assertion(body)
    assert not any(d.field == "observed_at" for d in result.hard_reject)


def test_validate_allows_user_statement_valid_from_thirty_days_before_observed_at() -> None:
    body = AssertionCreate(
        entity_id="todo:cortex-date-guard-relax-for-statements",
        claim="Kaywan chose to relax the date guard in conversation.",
        confidence="confirmed",
        evidence="unit test AC1",
        derivation_type="user_statement",
        valid_from="2026-11-07",
        observed_at="2026-12-07T16:45:09Z",
    )
    result = validate_assertion(body)
    assert not result.rejected
    assert not any(d.field == "observed_at" for d in result.hard_reject)


def test_validate_allows_commitment_valid_from_thirty_days_before_observed_at() -> None:
    body = AssertionCreate(
        entity_id="todo:cortex-date-guard-relax-for-statements",
        claim="Will deliver the bind fix by month end.",
        confidence="believed",
        evidence="unit test AC2",
        derivation_type="commitment",
        valid_from="2026-11-07",
        observed_at="2026-12-07T16:45:09Z",
    )
    result = validate_assertion(body)
    assert not result.rejected
    assert not any(d.field == "observed_at" for d in result.hard_reject)


def test_validate_rejects_user_statement_valid_from_far_after_observed_at() -> None:
    body = AssertionCreate(
        entity_id="todo:cortex-date-guard-relax-for-statements",
        claim="Future-dated statement recorded too early.",
        confidence="confirmed",
        evidence="unit test AC3",
        derivation_type="user_statement",
        valid_from="2026-12-10",
        observed_at="2026-12-07T16:45:09Z",
    )
    result = validate_assertion(body)
    assert result.rejected
    observed_diags = [d for d in result.hard_reject if d.field == "observed_at"]
    assert observed_diags
    assert "after observed_at" in observed_diags[0].message


def test_validate_rejects_inference_valid_from_far_before_observed_at() -> None:
    body = AssertionCreate(
        entity_id="todo:cortex-date-guard-relax-for-statements",
        claim="Inferred fact from 2026-12-04 context.",
        confidence="believed",
        evidence="unit test AC4 inference",
        derivation_type="inference",
        valid_from="2026-12-04",
        observed_at="2026-12-07T16:45:09Z",
    )
    result = validate_assertion(body)
    assert result.rejected
    assert any(
        d.field == "observed_at" and "from valid_from" in d.message
        for d in result.hard_reject
    )


def test_validate_rejects_agent_observation_valid_from_far_before_observed_at() -> None:
    body = AssertionCreate(
        entity_id="todo:cortex-date-guard-relax-for-statements",
        claim="Observed runtime behavior on 2026-12-04.",
        confidence="confirmed",
        evidence="unit test AC4 agent_observation",
        derivation_type="agent_observation",
        valid_from="2026-12-04",
        observed_at="2026-12-07T16:45:09Z",
    )
    result = validate_assertion(body)
    assert result.rejected
    assert any(d.field == "observed_at" for d in result.hard_reject)


def test_validate_allows_claim_date_within_one_day_of_observed_at() -> None:
    body = AssertionCreate(
        entity_id="account:chase-mortgage-8787",
        claim="Chase call occurred 2026-08-04 with Ms. Laura Lambert.",
        confidence="confirmed",
        evidence="unit test",
        derivation_type="user_statement",
        valid_from="2026-08-04",
        observed_at="2026-08-05T16:45:09Z",
    )
    result = validate_assertion(body)
    assert not any(d.field == "observed_at" for d in result.hard_reject)


def test_create_assertion_impl_maps_future_valid_from_mismatch_to_422() -> None:
    with pytest.raises(HTTPException) as exc_info:
        _create_assertion_impl(
            {
                "entity_id": "account:chase-mortgage-8787",
                "claim": "Statement dated after recording.",
                "confidence": "confirmed",
                "evidence": "unit test",
                "derivation_type": "user_statement",
                "valid_from": "2026-08-10",
                "observed_at": "2026-08-05T16:45:09Z",
            }
        )
    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
