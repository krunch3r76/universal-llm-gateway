"""C1 call fields and purpose gate on local capability member POST."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from capability_tree.capability_urls import capability_url
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.core import PipelineRegistry
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import capabilities as capability_routes
from systems.proxy.routers.api.test_capabilities import _GOOD, _app

pytestmark = pytest.mark.offline

_READ_STEP = "c1_call_read_fixture_v1"
_WRITE_STEP = "c1_call_write_fixture_v1"


class _CallArgs(BaseModel):
    limit: int = Field(default=3, ge=1)


class _ReadCallHandler:
    step_type = _READ_STEP
    args_model = _CallArgs
    mutates = "read"


class _WriteCallHandler:
    step_type = _WRITE_STEP
    args_model = _CallArgs
    mutates = "write"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf-8")


def _declared_yaml(pipeline_id: str, step_type: str) -> str:
    return f"""
schema_version: 6
id: {pipeline_id}
version: "1.0"
type: demo
category: demo
output: only
steps:
  - name: only
    type: {step_type}
"""


def _write_minimal_root(root: Path) -> None:
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "pipe.yaml",
        """
schema_version: 6
id: demo-pipe
version: "1.0"
type: demo
category: demo
output: author
steps:
  - name: author
    type: generate
    model_ref: ok
    prompt_ref: demo.dummy
""",
    )
    _write(domain / "models.yaml", "models:\n  ok:\n    model: phi-4-q4-k-m-16384\n")
    _write(
        domain / "prompts.yaml",
        "prompts:\n  dummy:\n    description: fixture\n    template: hello\n",
    )


def _registry(root: Path) -> PipelineRegistry:
    registry = PipelineRegistry(
        search_paths=[str(root)],
        config_base_dir=root.parent,
    )
    registry.load()
    return registry


def _unregister(step_type: str) -> None:
    from systems.pipeline.core.domain_router import get_domain_router

    HandlerRegistry._generic_handler_classes.pop(step_type, None)
    get_domain_router()._generic_handler_classes.pop(step_type, None)


def _client(registry: PipelineRegistry, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    admitted: dict[str, int] = {"n": 0}

    async def _admit(
        _request: Any, _proxy: Any, _dispatch: Any
    ) -> JSONResponse:
        admitted["n"] += 1
        return JSONResponse(
            status_code=202,
            content={"execution_id": "exec-c1", "status": "running"},
            headers={"Location": "/api/v1/executions/exec-c1"},
        )

    monkeypatch.setattr(capability_routes, "admit_dispatch", _admit)
    app = FastAPI()
    app.include_router(capability_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=registry,
        is_pipeline_system_ready=True,
    )
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    app.state.admitted = admitted
    return TestClient(app)


def _dispatch_body(model: str, **extra: object) -> dict[str, object]:
    body: dict[str, object] = {"model": model, "messages": []}
    body.update(extra)
    return body


@pytest.fixture(autouse=True)
def _handlers() -> None:
    HandlerRegistry._ensure_initialized()


def test_call_no_new_fields_202_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(url, json=_dispatch_body("demo-pipe"))
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["execution_id"] == "exec-c1"
    assert body["purpose"] == "live"
    assert "idempotency_key" not in body
    assert "links" in body
    assert client.app.state.admitted["n"] == 1  # type: ignore[attr-defined]


def test_call_idempotency_key_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        json=_dispatch_body("demo-pipe", idempotency_key="idem-abc"),
    )
    assert response.status_code == 202, response.text
    assert response.json()["idempotency_key"] == "idem-abc"


@pytest.mark.parametrize(
    "bad_key",
    ["", "x" * 257],
)
def test_call_idempotency_key_invalid_is_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        json=_dispatch_body("demo-pipe", idempotency_key=bad_key),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_idempotency_key"
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


def test_call_target_thread_lone_surrogate_is_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        content=(
            b'{"model":"demo-pipe","messages":[],"target_thread":"\\ud800"}'
        ),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_body_encoding"
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


def test_call_model_lone_surrogate_is_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        content=b'{"model":"\\ud800","messages":[]}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_body_encoding"
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


def test_call_idempotency_key_lone_surrogate_is_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        content=b'{"model":"demo-pipe","messages":[],"idempotency_key":"\\ud800"}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_body_encoding"
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "bad_purpose",
    [1, None, [], {}, True],
)
def test_call_purpose_odd_types_422_admit_not_called(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_purpose: object,
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        json=_dispatch_body("demo-pipe", purpose=bad_purpose),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_purpose"
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "bad_key",
    [1, None, [], {}, True],
)
def test_call_idempotency_key_odd_types_422_admit_not_called(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_key: object,
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        json=_dispatch_body("demo-pipe", idempotency_key=bad_key),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_idempotency_key"
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


def test_call_purpose_live_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        json=_dispatch_body("demo-pipe", purpose="live"),
    )
    assert response.status_code == 202, response.text
    assert response.json()["purpose"] == "live"


def test_call_invalid_purpose_422_admit_not_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        json=_dispatch_body("demo-pipe", purpose="sandbox"),
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "error": "invalid_purpose",
        "allowed": ["live", "dry_run", "eval"],
    }
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


def test_call_dry_run_undeclared_member_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe")
    response = client.post(
        url,
        json=_dispatch_body("demo-pipe", purpose="dry_run"),
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "error": "purpose_not_supported",
        "purpose": "dry_run",
        "supported": ["live"],
    }
    assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]


def test_call_dry_run_mutates_write_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "write.yaml",
        _declared_yaml("write-pipe", _WRITE_STEP),
    )
    try:
        HandlerRegistry.register_class(_WriteCallHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "write-pipe")
        response = client.post(
            url,
            json=_dispatch_body("write-pipe", purpose="dry_run"),
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"] == "purpose_not_supported"
        assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]
    finally:
        _unregister(_WRITE_STEP)


def test_call_eval_mutates_write_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "write.yaml",
        _declared_yaml("write-pipe", _WRITE_STEP),
    )
    try:
        HandlerRegistry.register_class(_WriteCallHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "write-pipe")
        response = client.post(
            url,
            json=_dispatch_body("write-pipe", purpose="eval"),
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"] == "purpose_not_supported"
        assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]
    finally:
        _unregister(_WRITE_STEP)


def test_call_dry_run_mutates_read_202(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "read.yaml",
        _declared_yaml("read-pipe", _READ_STEP),
    )
    try:
        HandlerRegistry.register_class(_ReadCallHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "read-pipe")
        response = client.post(
            url,
            json=_dispatch_body("read-pipe", purpose="dry_run"),
        )
        assert response.status_code == 202, response.text
        assert response.json()["purpose"] == "dry_run"
        assert client.app.state.admitted["n"] == 1  # type: ignore[attr-defined]
    finally:
        _unregister(_READ_STEP)


def test_call_eval_mutates_read_202(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "read.yaml",
        _declared_yaml("read-pipe", _READ_STEP),
    )
    try:
        HandlerRegistry.register_class(_ReadCallHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "read-pipe")
        response = client.post(
            url,
            json=_dispatch_body("read-pipe", purpose="eval"),
        )
        assert response.status_code == 202, response.text
        assert response.json()["purpose"] == "eval"
        assert client.app.state.admitted["n"] == 1  # type: ignore[attr-defined]
    finally:
        _unregister(_READ_STEP)


def test_call_resolve_declaration_raises_dry_run_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "read.yaml",
        _declared_yaml("read-pipe", _READ_STEP),
    )
    try:
        HandlerRegistry.register_class(_ReadCallHandler)
        client = _client(_registry(root), monkeypatch)

        def _boom(_pipeline: object) -> tuple[None, None]:
            raise RuntimeError("declaration resolution failed")

        monkeypatch.setattr(capability_routes, "resolve_member_declaration", _boom)
        url = capability_url("demo", "read-pipe")
        response = client.post(
            url,
            json=_dispatch_body("read-pipe", purpose="dry_run"),
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"] == "purpose_not_supported"
        assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]
    finally:
        _unregister(_READ_STEP)


def test_satellite_call_path_still_relays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    forwarded_raw: list[bytes] = []

    def responder(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(
            202,
            json={"execution_id": "relay-exec"},
            headers={
                "location": "/api/v1/observability/demo-pipe/runs/relay-exec",
                "content-type": "application/json",
            },
        )

    client, _bus = _app(tmp_path, _GOOD, monkeypatch, responder)

    class _RelayUpstream:
        def build_request(self, **kwargs: object) -> httpx.Request:
            content = kwargs.get("content")
            if isinstance(content, bytes):
                forwarded_raw.append(content)
            method = str(kwargs["method"])
            url = str(kwargs["url"])
            headers = kwargs.get("headers") or {}
            hdrs = headers if isinstance(headers, dict) else {}
            return httpx.Request(method, f"http://localhost{url}", headers=hdrs)

        async def send(self, request: httpx.Request) -> httpx.Response:
            return responder(request)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        capability_routes,
        "make_async_client",
        lambda *args, **kwargs: _RelayUpstream(),
    )
    path = "/api/v1/capabilities/observability/demo-pipe"
    relayed = client.post(
        path,
        json={
            "model": "demo-pipe",
            "messages": [],
            "purpose": "dry_run",
            "idempotency_key": "relay-key",
        },
    )
    assert relayed.status_code == 202, relayed.text
    assert seen[-1].endswith("/demo-pipe")
    relayed_body = json.loads(forwarded_raw[-1])
    assert relayed_body["purpose"] == "dry_run"
    assert relayed_body["idempotency_key"] == "relay-key"
