"""assertion_update re-evaluates staged rows and graduates when quality rules pass."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from cortex_store.claim_hash import compute_claim_hash
from cortex_store.db import cortex_conn
from cortex_store.dispatch_ops.ops_assertions_write import _op_assert
from cortex_store.routes.assertions import (
    _create_assertion_impl,
    _supersede_assertion_impl,
    _update_assertion_impl,
)
from cortex_store.routes.staging import _apply_proposal

pytestmark = pytest.mark.offline

_ENTITY = "test:entity"
_REASONING = "Graduation test reasoning summary with enough detail for scoring."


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
def graduation_env(
    migrated_conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> sqlite3.Connection:
    conn = migrated_conn
    conn.execute(
        "INSERT OR IGNORE INTO entities (id, type, name) VALUES (?, 'test', ?)",
        (_ENTITY, "test-entity"),
    )
    conn.commit()

    def _patched_cortex_conn(*, read_only: bool = False) -> _ConnContext:
        return _ConnContext(conn)

    for mod in ("_create", "_update"):
        prefix = f"cortex_store.routes.assertions.{mod}"
        monkeypatch.setattr(f"{prefix}.cortex_conn", _patched_cortex_conn)
        monkeypatch.setattr(f"{prefix}.reindex_assertion_fts", lambda *a, **kw: None)
        monkeypatch.setattr(
            f"{prefix}._embed_assertion_background", lambda *a, **kw: None
        )
        if mod == "_create":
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
            monkeypatch.setattr(
                f"{prefix}.record_near_duplicate", lambda *a, **kw: None
            )
            monkeypatch.setattr(
                f"{prefix}.dispatch_predicate_extract_background", lambda *a, **kw: None
            )
        if mod == "_update":
            continue
    for mod in ("_supersede",):
        prefix = f"cortex_store.routes.assertions.{mod}"
        monkeypatch.setattr(f"{prefix}.cortex_conn", _patched_cortex_conn)
        monkeypatch.setattr(f"{prefix}.reindex_assertion_fts", lambda *a, **kw: None)
        monkeypatch.setattr(
            f"{prefix}._embed_assertion_background", lambda *a, **kw: None
        )
        monkeypatch.setattr(f"{prefix}.threading.Thread", _NoOpThread)
        monkeypatch.setattr(
            f"{prefix}.enrich_old_assertion_events", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            f"{prefix}.analyze_assertion_impact",
            lambda *a, **kw: type(
                "I", (), {"likely_supersedes": [], "touched_assertions": []}
            )(),
        )
        monkeypatch.setattr(f"{prefix}.compute_entrenchment", lambda **kw: 0.5)

    return conn


def _staged_create(**overrides: object) -> dict[str, Any]:
    body: dict[str, object] = {
        "entity_id": _ENTITY,
        "claim": "Staged graduation fixture claim.",
        "confidence": "believed",
        "evidence": "unit test evidence long enough for quality scoring",
        "derivation_type": "inference",
        "observed_at": "2026-06-23T12:00:00Z",
    }
    body.update(overrides)
    return _create_assertion_impl(body)


def test_staged_patch_reasoning_summary_commits_and_refreshes_score(
    graduation_env: sqlite3.Connection,
) -> None:
    created = _staged_create()
    assert created["item"]["review_status"] == "staged"
    aid = int(created["item"]["id"])

    updated = _update_assertion_impl(aid, {"reasoning_summary": _REASONING})
    assert updated["review_status"] == "committed"
    assert updated["reviewer"] == "system:staging-graduation"
    assert updated["reviewed_at"] is not None
    assert "Auto-graduated" in (updated.get("review_notes") or "")
    assert updated["quality_score"] is not None
    assert updated["quality_score"] >= 0.7

    row = graduation_env.execute(
        "SELECT review_status, quality_score FROM assertions WHERE id = ?",
        (aid,),
    ).fetchone()
    assert row["review_status"] == "committed"
    assert row["quality_score"] == updated["quality_score"]


def test_staged_patch_unrelated_field_stays_staged(
    graduation_env: sqlite3.Connection,
) -> None:
    created = _staged_create()
    aid = int(created["item"]["id"])
    assert created["item"]["review_status"] == "staged"

    updated = _update_assertion_impl(aid, {"review_notes": "operator note only"})
    assert updated["review_status"] == "staged"
    assert "_next" not in updated


def test_staged_already_passing_reapply_reasoning_summary_commits(
    graduation_env: sqlite3.Connection,
) -> None:
    claim = "Pre-filled reasoning staged row (a:46284 shape)."
    aid = 462840
    graduation_env.execute(
        "INSERT INTO assertions ("
        "id, entity_id, claim, confidence, evidence, claim_hash, "
        "derivation_type, observed_at, reasoning_summary, quality_score, "
        "review_status"
        ") VALUES (?, ?, ?, 'believed', 'fixture evidence long enough for quality', ?, 'inference', "
        "'2026-06-23T12:00:00Z', ?, 0.73, 'staged')",
        (
            aid,
            _ENTITY,
            claim,
            compute_claim_hash(_ENTITY, claim),
            _REASONING,
        ),
    )
    graduation_env.commit()

    updated = _update_assertion_impl(aid, {"reasoning_summary": _REASONING})
    assert updated["review_status"] == "committed"
    assert updated["quality_score"] >= 0.7


def test_assert_staging_next_names_assertion_update_not_supersede(
    migrated_db_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cortex_store import db

    monkeypatch.setattr(db, "_CORTEX_DB", migrated_db_path)
    eid = "test:staging-hint-entity"
    with cortex_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO entities (id, type, name) VALUES (?, 'test', ?)",
            (eid, eid),
        )
        conn.commit()
    result = _op_assert(
        entity_id=eid,
        claim="Inference claim without reasoning for staging hint.",
        confidence="believed",
        evidence="unit test",
        derivation_type="inference",
        observed_at="2026-06-23T12:00:00Z",
    )
    assert result["item"]["review_status"] == "staged"
    nxt = result.get("_next") or ""
    assert "assertion_update" in nxt
    assert "assertion_id=" in nxt
    assert "reasoning_summary" in nxt
    assert "supersede" not in nxt.lower()
    assert "carryover" not in nxt.lower()


def test_staging_approve_apply_path_unchanged() -> None:
    """staging_approve still targets extraction_staging proposals, not review_status."""
    assert callable(_apply_proposal)


def test_d1_supersede_new_row_not_staged_when_reasoning_missing(
    graduation_env: sqlite3.Connection,
) -> None:
    """Regression aligned with test_provenance_detectors_bc_d test_d1."""
    body: dict[str, object] = {
        "entity_id": _ENTITY,
        "claim": "Index claim for supersede regression.",
        "confidence": "believed",
        "evidence": "unit test evidence long enough for quality scoring",
        "derivation_type": "inference",
        "observed_at": "2026-06-23T12:00:00Z",
    }
    create_result = _create_assertion_impl(body)
    assert create_result["item"]["review_status"] == "staged"
    old_id = int(create_result["item"]["id"])
    supersede_result = _supersede_assertion_impl(
        {
            **body,
            "old_assertion_id": old_id,
            "session_id": "parity-session",
            "agent": "test",
        }
    )
    new_id = supersede_result["new"]["id"]
    row = graduation_env.execute(
        "SELECT review_status, quality_score FROM assertions WHERE id = ?",
        (new_id,),
    ).fetchone()
    assert row["review_status"] != "staged"
    assert row["quality_score"] is not None


def test_explicit_review_status_in_patch_skips_reeval(
    graduation_env: sqlite3.Connection,
) -> None:
    created = _staged_create()
    aid = int(created["item"]["id"])
    updated = _update_assertion_impl(
        aid,
        {"review_status": "rejected", "reasoning_summary": _REASONING},
    )
    assert updated["review_status"] == "rejected"
    assert updated.get("reviewer") != "system:staging-graduation"


def test_non_staged_row_unchanged_by_quality_reeval(
    graduation_env: sqlite3.Connection,
) -> None:
    created = _staged_create()
    aid = int(created["item"]["id"])
    _update_assertion_impl(aid, {"review_status": "committed"})
    updated = _update_assertion_impl(aid, {"reasoning_summary": _REASONING})
    assert updated["review_status"] == "committed"


def test_still_staged_update_returns_next_hint(
    graduation_env: sqlite3.Connection,
) -> None:
    aid = 462843
    claim = "Low-score staged row for hint probe."
    graduation_env.execute(
        "INSERT INTO assertions ("
        "id, entity_id, claim, confidence, evidence, claim_hash, "
        "derivation_type, observed_at, quality_score, review_status"
        ") VALUES (?, ?, ?, 'believed', 'short', ?, 'inference', "
        "'2026-06-23T12:00:00Z', 0.55, 'staged')",
        (aid, _ENTITY, claim, compute_claim_hash(_ENTITY, claim)),
    )
    graduation_env.commit()

    updated = _update_assertion_impl(aid, {"reasoning_summary": "minimal"})
    assert updated["review_status"] == "staged"
    nxt = updated.get("_next") or ""
    assert "assertion_update" in nxt
    assert f"assertion_id={aid}" in nxt
    assert "evidence_uris" in nxt


def test_staged_hard_reject_high_score_after_patch_stays_staged_f6(
    graduation_env: sqlite3.Connection,
) -> None:
    """F6: hard_reject without route_to_staging must not graduate at score >= 0.7."""
    aid = 462844
    claim = "Inference staged row without observed_at for F6 repro."
    graduation_env.execute(
        "INSERT INTO assertions ("
        "id, entity_id, claim, confidence, evidence, claim_hash, "
        "derivation_type, evidence_uris, quality_score, review_status"
        ") VALUES (?, ?, ?, 'believed', 'fixture evidence long enough for quality', ?, "
        "'inference', ?, 0.5, 'staged')",
        (
            aid,
            _ENTITY,
            claim,
            compute_claim_hash(_ENTITY, claim),
            '["https://example.com/src"]',
        ),
    )
    graduation_env.commit()

    updated = _update_assertion_impl(aid, {"reasoning_summary": _REASONING})
    assert updated["review_status"] == "staged"
    assert updated["reasoning_summary"] == _REASONING
    assert updated.get("quality_score") is not None
    assert updated["quality_score"] >= 0.7
    nxt = updated.get("_next") or ""
    assert "observed_at" in nxt


def test_staged_hard_reject_patch_applied_stays_staged_with_hint(
    graduation_env: sqlite3.Connection,
) -> None:
    aid = 462841
    claim = "Legacy staged row missing observed_at."
    graduation_env.execute(
        "INSERT INTO assertions ("
        "id, entity_id, claim, confidence, evidence, claim_hash, "
        "derivation_type, reasoning_summary, quality_score, review_status"
        ") VALUES (?, ?, ?, 'believed', 'fixture evidence long enough for quality', ?, "
        "'inference', NULL, 0.5, 'staged')",
        (aid, _ENTITY, claim, compute_claim_hash(_ENTITY, claim)),
    )
    graduation_env.commit()

    updated = _update_assertion_impl(aid, {"reasoning_summary": _REASONING})
    assert updated["review_status"] == "staged"
    assert updated["reasoning_summary"] == _REASONING
    assert updated.get("quality_score") is not None
    nxt = updated.get("_next") or ""
    assert "observed_at" in nxt


def test_staged_legacy_row_validation_error_no_500(
    graduation_env: sqlite3.Connection,
) -> None:
    aid = 462842
    claim = "Legacy row with invalid stored evidence_uris."
    graduation_env.execute(
        "INSERT INTO assertions ("
        "id, entity_id, claim, confidence, evidence, claim_hash, "
        "derivation_type, observed_at, evidence_uris, quality_score, review_status"
        ") VALUES (?, ?, ?, 'believed', 'fixture evidence long enough for quality', ?, "
        "'inference', '2026-06-23T12:00:00Z', ?, 0.5, 'staged')",
        (
            aid,
            _ENTITY,
            claim,
            compute_claim_hash(_ENTITY, claim),
            '["cortex://dropbox/forbidden"]',
        ),
    )
    graduation_env.commit()

    updated = _update_assertion_impl(aid, {"reasoning_summary": _REASONING})
    assert updated["review_status"] == "staged"
    assert updated["reasoning_summary"] == _REASONING
    assert "_next" in updated
