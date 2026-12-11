"""Regression pin: read_only+implement → Stargate persona_violation."""

from __future__ import annotations

import pytest

from systems.frontier_consult.admission import FrontierEndpointError
from systems.frontier_consult.generate_lane_ac_observer import (
    validate_generate_contract_packet_rules,
)


def test_read_only_implement_raises_persona_violation() -> None:
    with pytest.raises(FrontierEndpointError) as exc_info:
        validate_generate_contract_packet_rules(
            request_id="r",
            contract="implement",
            packet_path="p.md",
            read_only=True,
        )
    err = exc_info.value
    assert err.status_code == 422
    assert err.code == "persona_violation"
    assert err.field == "read_only"
    assert err.to_dict()["error"]["code"] == "persona_violation"


def test_read_only_false_implement_does_not_raise() -> None:
    validate_generate_contract_packet_rules(
        request_id="r",
        contract="implement",
        packet_path="p.md",
        read_only=False,
    )
