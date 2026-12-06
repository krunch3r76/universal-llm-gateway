"""P-R custody read endpoint: R6 selectors E1-E6.

``GET /v1/cse-session/custody`` and ``/custody/{registration_id}`` are read
through the real app on a private registry. Rows are seeded directly
("labeled setup"); no child process and no ``/proc`` is involved.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from claude_bundles import cdp_lane
from claude_bundles import cdp_registry as reg
from claude_bundles.cdp_registry.custody import custody_decision
from fastapi.testclient import TestClient

pytestmark = pytest.mark.offline

_LIST = "/v1/cse-session/custody"
_SECRETS = {
    "proof_digest": "a" * 64,
    "admission_op_id": "adm-x",
    "request_fingerprint": "fp-x",
    "owner_binding_id": "ob-secret-1",
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    """The app on a private registry (the ``isolated_registry`` pattern)."""
    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    for name, value in {
        "REGISTRY_DIR": root,
        "REGISTRY_LOG": root / "registry.jsonl",
        "ACTIVE_JSON": root / "active.json",
        "SESSIONS_JSON": root / "sessions.json",
        "SESSION_TRANSITIONS_JSONL": root / "session_transitions.jsonl",
        "PORTS_LOCK": root / "ports.lock",
        "REGISTRATIONS_DIR": regs,
    }.items():
        monkeypatch.setattr(reg._store, name, value)
    monkeypatch.setattr(reg, "_HELD_LOCKS", {})

    from cdp_ask.app import create_app

    return TestClient(create_app(), raise_server_exceptions=False)


def _custody(rid: str, **fields: Any) -> dict[str, Any]:
    """Labeled setup: a schema-1 custody record carrying every secret field."""
    return {
        "schema": 1,
        "registration_id": rid,
        "job_authority": "service_execution",
        "job_id": "e-1",
        "owner_epoch": 1,
        "owner_ref": "project-ask-111",
        "custody_state": "owned",
        **_SECRETS,
        **fields,
    }


def _seed(rows: dict[str, dict[str, Any]]) -> None:
    """Labeled setup: write whole rows under the real lock."""
    with reg._store.ports_lock():
        active = reg._store.load_active()
        for rid, fields in rows.items():
            active[rid] = {
                "registration_id": rid,
                "port": 9300,
                "profile_suffix": f"reg-{rid}",
                "holder": "project-ask-111",
                "purpose": "ask",
                "status": "active",
                "chrome_pid": 4401,
                "root_starttime_ticks": 777,
                **fields,
            }
        reg._store.write_active(active)


def _five_reasons() -> dict[str, dict[str, Any]]:
    exact_exit = {
        "cleanup_op_id": "c-1",
        "chrome_pid": 4401,
        "root_starttime_ticks": 777,
    }
    return {
        "e-owned-retained": {
            "status": "retained",
            "custody": _custody("e-owned-retained"),
        },
        "d-exited": {
            "status": "released",
            "custody": _custody(
                "d-exited", custody_state="exited", verified_exit=exact_exit
            ),
        },
        "c-legacy": {},
        "b-unreadable": {"custody": _custody("b-unreadable", schema=2)},
        "a-unresolved": {
            "registration_readiness": "pending",
            "custody": _custody("a-unresolved"),
        },
    }


def _state() -> tuple[bytes, int]:
    log = reg._store.REGISTRY_LOG
    lines = len(log.read_text().splitlines()) if log.exists() else 0
    return reg._store.ACTIVE_JSON.read_bytes(), lines


def test_modules_under_test_come_from_this_tree(
    client: TestClient, tmp_path: Path
) -> None:
    import cdp_ask.app

    tree = Path(__file__).resolve().parents[2]
    for module in (cdp_ask.app, reg._store):
        assert Path(module.__file__).resolve().is_relative_to(tree), module.__file__
    assert reg._store.ACTIVE_JSON.is_relative_to(tmp_path)


def test_custody_list_projects_c0_decision_per_row(client: TestClient) -> None:
    _seed(_five_reasons())
    stored = reg._store.load_active()

    resp = client.get(_LIST)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "registry.active"
    rows = body["rows"]
    assert [row["registration_id"] for row in rows] == sorted(stored)
    reasons: dict[str, int] = {}
    for row in rows:
        decision = custody_decision(stored[row["registration_id"]])
        assert (row["retain"], row["reason"]) == (decision.retain, decision.reason), row
        assert row["status"] == stored[row["registration_id"]]["status"]
        reasons[decision.reason] = reasons.get(decision.reason, 0) + 1
    assert reasons == {
        "custody_owned": 1,
        "verified_exit": 1,
        "unprotected": 1,
        "state_unreadable": 1,
        "registration_unresolved": 1,
    }
    assert body["counts"] == {"retain": 3, "not_retained": 2, "by_reason": reasons}
    by_id = {row["registration_id"]: row for row in rows}
    assert by_id["b-unreadable"]["custody"] is None  # a rule-1 row
    assert by_id["c-legacy"]["custody"] is None
    assert by_id["d-exited"]["custody"]["verified_exit"] == {
        "cleanup_op_id": "c-1",
        "chrome_pid": 4401,
        "root_starttime_ticks": 777,
    }
    assert by_id["e-owned-retained"]["custody"] == {
        "schema": 1,
        "job_authority": "service_execution",
        "job_id": "e-1",
        "owner_epoch": 1,
        "owner_ref": "project-ask-111",
        "custody_state": "owned",
        "verified_exit": None,
    }


def test_custody_read_discloses_no_proof_or_binding(client: TestClient) -> None:
    _seed(_five_reasons())
    stored = reg._store.load_active()
    assert stored["e-owned-retained"]["custody"]["owner_binding_id"] == "ob-secret-1"

    responses = [client.get(_LIST)] + [client.get(f"{_LIST}/{rid}") for rid in stored]

    for resp in responses:
        assert resp.status_code == 200, resp.text
        for value in _SECRETS.values():
            assert value not in resp.text, f"{value!r} disclosed by {resp.url}"
        assert "owner_binding_id" not in resp.text, resp.url
    # No registration_readiness on the row and no verified_exit in its custody.
    plain = client.get(f"{_LIST}/e-owned-retained").json()
    assert "registration_readiness" not in stored["e-owned-retained"]
    assert plain["registration_readiness"] is None
    assert plain["custody"]["verified_exit"] is None


def test_custody_view_of_a_stored_value_that_is_not_a_row() -> None:
    from cdp_ask.cse_session_custody import project_custody_row

    view = project_custody_row("junk", ["not", "a", "row"])

    # Nothing can be decided about it, so it is shown as retained and unreadable.
    assert view.model_dump(by_alias=True) == {
        "registration_id": "junk",
        "status": None,
        "purpose": None,
        "holder": None,
        "chrome_pid": None,
        "root_starttime_ticks": None,
        "registration_readiness": None,
        "retain": True,
        "reason": "state_unreadable",
        "custody": None,
    }


def test_custody_read_by_id_matches_list_entry(client: TestClient) -> None:
    _seed(_five_reasons())

    listed = {row["registration_id"]: row for row in client.get(_LIST).json()["rows"]}

    assert len(listed) == 5
    for rid, entry in listed.items():
        resp = client.get(f"{_LIST}/{rid}")
        assert resp.status_code == 200, resp.text
        assert resp.json() == entry, rid
        assert {"retain", "reason", "custody", "chrome_pid"} <= set(resp.json())


def test_custody_read_unknown_id_is_404_envelope(client: TestClient) -> None:
    _seed(_five_reasons())

    resp = client.get(f"{_LIST}/no-such-registration")

    assert resp.status_code == 404, resp.text
    body = resp.json()
    assert isinstance(body, dict), body
    assert isinstance(body.pop("message"), str)
    assert body == {
        "code": "registration_not_found",
        "source": "rpc",
        "retryable": False,
        "data": {"registration_id": "no-such-registration"},
    }


def _candidate_caller() -> bool:
    """True when the caller two frames up is cdp_ask or claude_bundles code."""
    filename = sys._getframe(2).f_code.co_filename
    in_candidate = "/libs/cdp_ask/" in filename or "/libs/claude_bundles/" in filename
    return in_candidate and "/test_" not in filename


def test_custody_read_is_pure_over_load_active(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(_five_reasons())
    before = _state()
    real_time = time.time

    def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the custody read must not lock, write, probe or signal")

    def _no_clock() -> float:
        # The HTTP test client logs each request, and logging reads the clock,
        # so the refusal applies to callers in the code under test only.
        if _candidate_caller():
            raise AssertionError("the custody read must not read the clock")
        return real_time()

    with monkeypatch.context() as scoped:
        for target, name in (
            (reg._store, "ports_lock"),
            (reg._store, "open_lock"),
            (reg._store, "write_active"),
            (reg._store, "append_log"),
            (cdp_lane, "launch_identity"),
            (os, "kill"),
        ):
            scoped.setattr(target, name, _refuse)
        scoped.setattr(time, "time", _no_clock)

        listed = client.get(_LIST)
        one = client.get(f"{_LIST}/e-owned-retained")

    assert listed.status_code == 200, listed.text
    assert one.status_code == 200, one.text
    assert len(listed.json()["rows"]) == 5
    assert _state() == before


def test_custody_and_reattach_house_served_in_openapi(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]

    def _ref_name(operation: dict[str, Any]) -> str:
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        return schema["$ref"].rsplit("/", 1)[1]

    list_op = spec["paths"]["/v1/cse-session/custody"]["get"]
    one_op = spec["paths"]["/v1/cse-session/custody/{registration_id}"]["get"]
    list_schema = schemas[_ref_name(list_op)]
    row_name = _ref_name(one_op)
    row_schema = schemas[row_name]
    assert list_schema["properties"]["rows"]["items"]["$ref"].endswith(f"/{row_name}")
    assert {"source", "rows", "counts"} <= set(list_schema["properties"])
    assert {"registration_id", "retain", "reason", "custody"} <= set(
        row_schema["properties"]
    )
    assert "404" in one_op["responses"]
    # Neither the row nor any model it refers to has the binding or a proof field.
    custody_ref = next(
        option["$ref"].rsplit("/", 1)[1]
        for option in row_schema["properties"]["custody"]["anyOf"]
        if "$ref" in option
    )
    for name in (row_name, custody_ref):
        assert not set(_SECRETS) & set(schemas[name]["properties"]), name
    assert {"schema", "job_authority", "job_id", "verified_exit"} <= set(
        schemas[custody_ref]["properties"]
    )

    post = spec["paths"]["/v1/project-ask/reattach-house"]["post"]
    body_ref = post["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    body_schema = schemas[body_ref.rsplit("/", 1)[1]]
    assert post["requestBody"]["required"] is True
    assert body_schema["type"] == "object"
    assert {"purpose", "registration_id", "owner_binding_id"} <= set(
        body_schema["properties"]
    )
