"""Cortex dispatch must forward resolution_status and fulfillment_assertion_id."""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from cortex_store.dispatch_ops.ops_assertions_update import (
    _ASSERTION_UPDATE_ACCEPTED_KEYS,
    _op_assertion_update,
)
from cortex_store.dispatch_ops.ops_assertions_write import _op_assert

pytestmark = pytest.mark.offline

_ASK_FIELDS = ("resolution_status", "fulfillment_assertion_id")


class _FakeConn:
    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _patch_assert_create_path(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Stub entity resolution and route create so only the dispatch body is observed."""
    seen: dict[str, object] = {}

    def fake_create(
        body: dict[str, object], *, candidate_recall: object = None
    ) -> dict[str, object]:
        seen.clear()
        seen.update(body)
        return {"item": {"id": 1}}

    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_write._create_assertion_impl",
        fake_create,
    )
    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_write.cortex_conn",
        lambda: _FakeConn(),
    )
    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_write.resolve_entity_reference",
        lambda *_a, **_k: SimpleNamespace(entity_id="todo:ask-bind"),
    )
    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_write.build_assert_nudge",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_write.take_staged_candidate_recall",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_write.record",
        lambda *_a, **_k: None,
    )
    return seen


def test_assert_forwards_resolution_status(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_assert_create_path(monkeypatch)
    result = _op_assert(
        entity_id="todo:ask-bind",
        claim="open bind ask",
        confidence="believed",
        evidence="unit test",
        resolution_status="pending",
    )
    assert "error" not in result, result
    assert seen.get("resolution_status") == "pending"


def test_assert_forwards_fulfillment_assertion_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _patch_assert_create_path(monkeypatch)
    result = _op_assert(
        entity_id="todo:ask-bind",
        claim="fulfillment pointer",
        confidence="believed",
        evidence="unit test",
        fulfillment_assertion_id=45942,
    )
    assert "error" not in result, result
    assert seen.get("fulfillment_assertion_id") == 45942


@pytest.mark.parametrize("field", _ASK_FIELDS)
def test_assertion_update_declares_ask_field(field: str) -> None:
    params = inspect.signature(_op_assertion_update).parameters
    assert field in params, f"{field} falls through to **extra and is discarded"
    assert field in _ASSERTION_UPDATE_ACCEPTED_KEYS


def test_assertion_update_forwards_both_ask_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def _fake_impl(assertion_id: int, body: dict[str, object]) -> dict[str, object]:
        seen.update(body)
        return {"item": {"id": assertion_id}}

    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_update._update_assertion_impl",
        _fake_impl,
    )
    result = _op_assertion_update(
        assertion_id=45942,
        resolution_status="fulfilled",
        fulfillment_assertion_id=46001,
    )

    assert "error" not in result, result
    assert seen == {
        "resolution_status": "fulfilled",
        "fulfillment_assertion_id": 46001,
    }
    warnings = result.get("validation_warnings") or []
    assert not warnings


def test_assertion_update_unknown_key_still_discard_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_update._update_assertion_impl",
        lambda assertion_id, body: {"item": {"id": assertion_id}},
    )
    result = _op_assertion_update(
        assertion_id=1,
        resolution_status="pending",
        legacy_unknown_field="dropped",
    )
    assert "error" not in result, result
    warnings = result.get("validation_warnings") or []
    assert {w["field"] for w in warnings} == {"legacy_unknown_field"}
    assert all(w["category"] == "dispatch" for w in warnings)
