"""GIW ``_effective_read_only`` precedence (GIW code unchanged; exposure tests)."""

from __future__ import annotations

from services.git_integration_worker.models.cursor_api import CursorDispatchRequest
from services.git_integration_worker.routes.cursor_sdk import (
    _caller_explicitly_set_read_only,
    _effective_read_only,
)


def _minimal_req(**overrides: object) -> CursorDispatchRequest:
    base = {
        "thread_id": "t1",
        "model": "cursor/composer-2.5",
        "dispatch_id": "d1",
        "execution_id": "e1",
        "message": "hello",
    }
    base.update(overrides)
    return CursorDispatchRequest.model_validate(base)


def test_omitted_consult_defaults_true() -> None:
    req = _minimal_req()
    assert not _caller_explicitly_set_read_only(req)
    assert _effective_read_only(req, "consult") is True


def test_omitted_implement_defaults_false() -> None:
    req = _minimal_req()
    assert _effective_read_only(req, "implement") is False


def test_explicit_false_overrides_consult_default() -> None:
    req = _minimal_req(read_only=False)
    assert _caller_explicitly_set_read_only(req)
    assert _effective_read_only(req, "consult") is False


def test_explicit_true_overrides_freeform_default() -> None:
    req = _minimal_req(read_only=True)
    assert _caller_explicitly_set_read_only(req)
    assert _effective_read_only(req, "freeform") is True
