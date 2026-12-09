"""Unit tests for claim address normalization messages (ADDRESS_UNREACHABLE_SHAPE)."""

from __future__ import annotations

import pytest

from services.git_integration_worker.cursor_sdk_claim_address import (
    CLAIM_ADDRESS_FIELD_DESCRIPTION,
    AddressValidationError,
    normalize_address,
)


def test_claim_address_field_description_names_kind_and_grok_bot_keys() -> None:
    assert "kind" in CLAIM_ADDRESS_FIELD_DESCRIPTION
    assert "grok_bot" in CLAIM_ADDRESS_FIELD_DESCRIPTION
    assert "agent_id" in CLAIM_ADDRESS_FIELD_DESCRIPTION
    assert "grok_bot+agent_id" not in CLAIM_ADDRESS_FIELD_DESCRIPTION


def test_address_unreachable_shape_summary_names_kind_and_grok_bot_keys() -> None:
    with pytest.raises(AddressValidationError) as excinfo:
        normalize_address({"grok_bot": "wrong-key", "agent_id": "abc"})
    err = excinfo.value
    assert err.code == "ADDRESS_UNREACHABLE_SHAPE"
    msg = str(err)
    assert "kind" in msg
    assert "grok_bot" in msg
    assert "agent_id" in msg
    assert "grok_bot+agent_id" not in msg
    assert '{"kind":"grok_bot"' in msg


def test_grok_bot_missing_agent_id_refusal_names_kind_and_agent_id() -> None:
    with pytest.raises(AddressValidationError) as excinfo:
        normalize_address({"kind": "grok_bot"})
    err = excinfo.value
    assert err.code == "ADDRESS_UNREACHABLE_SHAPE"
    msg = str(err)
    assert "kind" in msg
    assert "grok_bot" in msg
    assert "agent_id" in msg
    assert '{"kind":"grok_bot"' in msg
