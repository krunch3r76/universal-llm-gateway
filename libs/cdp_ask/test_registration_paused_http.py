"""HTTP rendering tests for RegistrationPaused (P-C packet §4 C4)."""

from __future__ import annotations

import json

import pytest
from claude_bundles.cdp_registry.custody import RegistrationPaused
from claude_bundles.cdp_registry.models import RegistryError
from fastapi.testclient import TestClient

from cdp_ask.app import create_app
from cdp_ask.execution_store import ExecutionStore

_RETAIN_REASON_RETRYABLE: dict[str, bool] = {
    "registration_unresolved": True,
    "transfer_pending": True,
    "cleanup_pending": True,
    "exit_unverified": True,
    "custody_owned": False,
    "state_unreadable": False,
}


@pytest.mark.parametrize("reason", list(_RETAIN_REASON_RETRYABLE))
def test_registration_paused_renders_top_level_409(reason: str) -> None:
    app = create_app(store=ExecutionStore())
    route_name = f"/test/registration-paused/{reason}"

    @app.get(route_name)
    def _raise_pause(marker: str = "ignored-marker") -> None:  # noqa: ARG001
        raise RegistrationPaused(registration_id="r-1", reason=reason)

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(route_name, params={"marker": "secret-marker-token"})
    assert response.status_code == 409
    body = response.json()
    assert body == {
        "code": "registration_paused",
        "message": "registration paused",
        "source": "rpc",
        "retryable": _RETAIN_REASON_RETRYABLE[reason],
        "data": {"registration_id": "r-1", "reason": reason},
    }
    assert "detail" not in body
    assert "secret-marker-token" not in json.dumps(body)

    with pytest.raises(ValueError):
        RegistrationPaused(registration_id="", reason=reason)
    with pytest.raises(ValueError):
        RegistrationPaused(registration_id="r-1", reason="verified_exit")

    assert not issubclass(RegistrationPaused, RegistryError)

    drain = client.get("/v1/project-ask/drain-state")
    assert drain.status_code == 200
    assert isinstance(drain.json(), dict)
