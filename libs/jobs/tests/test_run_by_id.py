"""Run-by-id read route without a job segment in the path."""

from __future__ import annotations

import pytest

from jobs.tests.conftest import HEADERS, create

_UNKNOWN_RUN = "0123456789abcdef0123456789abcdef"


@pytest.mark.offline
def test_run_by_id_returns_representation(client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client.app.state.jobs_runner, "schedule", lambda _run_id: None)
    created = create(client, "silent")
    run_id = created["run_id"]
    response = client.get(f"/api/v1/jobs/runs/{run_id}", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == run_id
    assert body["source"] == "jobs.journal"
    assert body["status"] == "admitted"
    with_job = client.get(f"/api/v1/jobs/silent/runs/{run_id}", headers=HEADERS)
    assert with_job.status_code == 200
    assert body["status"] == with_job.json()["status"]


@pytest.mark.offline
def test_run_by_id_unknown_run_404(client) -> None:
    response = client.get(f"/api/v1/jobs/runs/{_UNKNOWN_RUN}", headers=HEADERS)
    assert response.status_code == 404
    assert response.json()["code"] == "run_not_found"


@pytest.mark.offline
def test_run_by_id_route_shape(client) -> None:
    created = create(client, "silent")
    run_id = created["run_id"]
    by_id = client.get(f"/api/v1/jobs/runs/{run_id}", headers=HEADERS)
    assert by_id.status_code == 200
    assert by_id.json()["run_id"] == run_id
    missing_collection = client.get("/api/v1/jobs/runs", headers=HEADERS)
    assert missing_collection.status_code == 404
    assert missing_collection.json()["code"] == "job_not_found"