"""R6 staging exemption for observation derivation types and friction defaults (i3b)."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from cortex_store.assertion_quality import validate_assertion
from cortex_store.dispatch_ops.ops_assertions_friction import _op_friction
from cortex_store.dispatch_ops.ops_assertions_write import _op_assert
from cortex_store.models import AssertionCreate
from cortex_store.routes.assertions import _create_assertion_impl

pytestmark = pytest.mark.offline

_ENTITY = "test:observation-r6-entity"


class _NoOpThread:
    def __init__(self, *a: Any, **kw: Any) -> None:
        pass

    def start(self) -> None:
        return None


class _ConnContext:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, *args: object) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def close(self) -> None:
        return None


@pytest.fixture
def observation_r6_env(
    migrated_conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> sqlite3.Connection:
    conn = migrated_conn
    for eid, etype, name in (
        (_ENTITY, "test", "observation-r6"),
        ("service:cortex-api", "service", "cortex-api"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO entities (id, type, name) VALUES (?, ?, ?)",
            (eid, etype, name),
        )
    conn.commit()

    def _patched_cortex_conn(*, read_only: bool = False) -> _ConnContext:
        return _ConnContext(conn)

    for mod in ("_create",):
        prefix = f"cortex_store.routes.assertions.{mod}"
        monkeypatch.setattr(f"{prefix}.cortex_conn", _patched_cortex_conn)
        monkeypatch.setattr(f"{prefix}.reindex_assertion_fts", lambda *a, **kw: None)
        monkeypatch.setattr(
            f"{prefix}._embed_assertion_background", lambda *a, **kw: None
        )
        monkeypatch.setattr(f"{prefix}.threading.Thread", _NoOpThread)
        monkeypatch.setattr(
            f"{prefix}.guard_assertion_write",
            lambda *a, **kw: type(
                "G",
                (),
                {
                    "allowed": True,
                    "block_detail": "",
                    "review_status": None,
                    "contradiction_warnings": [],
                },
            )(),
        )
        monkeypatch.setattr(
            f"{prefix}.check_contradictions",
            lambda *a, **kw: type("C", (), {"flagged": False})(),
        )
        monkeypatch.setattr(f"{prefix}.check_near_duplicate", lambda *a, **kw: None)
        monkeypatch.setattr(f"{prefix}.record_near_duplicate", lambda *a, **kw: None)
        monkeypatch.setattr(
            f"{prefix}.dispatch_predicate_extract_background", lambda *a, **kw: None
        )

    for target in (
        "cortex_store.dispatch_ops.ops_assertions_friction.cortex_conn",
        "cortex_store.dispatch_ops.ops_assertions_friction._resolve_friction_owner_entity_id",
    ):
        if target.endswith("_resolve_friction_owner_entity_id"):
            monkeypatch.setattr(target, lambda eid: eid)
        else:
            monkeypatch.setattr(target, _patched_cortex_conn)

    monkeypatch.setattr(
        "cortex_store.dispatch_ops.ops_assertions_friction.record",
        lambda *a, **kw: None,
    )
    return conn


def _observation_body(derivation_type: str, **overrides: object) -> AssertionCreate:
    base = {
        "entity_id": "service:cortex-api",
        "claim": "Observation claim without reasoning summary.",
        "confidence": "believed",
        "evidence": "tool output long enough for scoring",
        "derivation_type": derivation_type,
        "observed_at": "2026-06-23T12:00:00Z",
    }
    base.update(overrides)
    return AssertionCreate(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "derivation_type",
    ["agent_observation", "user_statement", "direct_observation"],
)
def test_observation_missing_reasoning_summary_not_staged_by_r6(
    derivation_type: str,
) -> None:
    result = validate_assertion(_observation_body(derivation_type))
    assert not result.rejected
    assert result.route_to_staging is False
    assert not any(w.field == "reasoning_summary" for w in result.warnings)


def test_inference_missing_reasoning_summary_still_stages() -> None:
    body = AssertionCreate(
        entity_id="service:cortex-api",
        claim="Inference without reasoning.",
        confidence="believed",
        evidence="unit test evidence long enough",
        derivation_type="inference",
        evidence_uris=["cortex://assertion/1"],
        observed_at="2026-06-23T12:00:00Z",
    )
    result = validate_assertion(body)
    assert result.route_to_staging is True
    assert any(w.field == "reasoning_summary" for w in result.warnings)


def test_create_observation_without_reasoning_not_staged(
    observation_r6_env: sqlite3.Connection,
) -> None:
    for derivation_type in ("agent_observation", "user_statement"):
        result = _create_assertion_impl(
            {
                "entity_id": _ENTITY,
                "claim": f"{derivation_type} create sans reasoning.",
                "confidence": "believed",
                "evidence": "integration test evidence long enough",
                "derivation_type": derivation_type,
                "observed_at": "2026-06-23T12:00:00Z",
            }
        )
        assert result["item"]["review_status"] != "staged"


def test_create_inference_without_reasoning_staged_and_next_names_assertion_update(
    migrated_db_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cortex_store.conftest import bind_cortex_db
    from cortex_store.db import cortex_conn

    bind_cortex_db(monkeypatch, migrated_db_path)  # type: ignore[arg-type]
    with cortex_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO entities (id, type, name) VALUES (?, 'test', ?)",
            (_ENTITY, _ENTITY),
        )
        conn.commit()
    result = _op_assert(
        entity_id=_ENTITY,
        claim="Inference create without reasoning for _next probe.",
        confidence="believed",
        evidence="unit test evidence long enough",
        derivation_type="inference",
        observed_at="2026-06-23T12:00:00Z",
    )
    assert result["item"]["review_status"] == "staged"
    nxt = result.get("_next") or ""
    assert "assertion_update" in nxt
    assert "reasoning_summary" in nxt


def test_friction_default_reasoning_summary_not_staged_for_r6(
    observation_r6_env: sqlite3.Connection,
) -> None:
    result = _op_friction(
        service="service:cortex-api",
        category="tool_error",
        note="Friction without explicit reasoning summary.",
        agent="pytest",
    )
    assert "error" not in result
    assert result["item"]["review_status"] != "staged"
    row = observation_r6_env.execute(
        "SELECT reasoning_summary FROM assertions WHERE id = ?",
        (result["item"]["id"],),
    ).fetchone()
    assert row["reasoning_summary"] == (
        "friction[tool_error]: Friction without explicit reasoning summary."
    )


def test_friction_explicit_reasoning_summary_preserved(
    observation_r6_env: sqlite3.Connection,
) -> None:
    explicit = "Operator-supplied friction reasoning."
    result = _op_friction(
        service="service:cortex-api",
        category="doc_drift",
        note="Note body.",
        reasoning_summary=explicit,
        agent="pytest",
    )
    assert "error" not in result
    row = observation_r6_env.execute(
        "SELECT reasoning_summary FROM assertions WHERE id = ?",
        (result["item"]["id"],),
    ).fetchone()
    assert row["reasoning_summary"] == explicit
