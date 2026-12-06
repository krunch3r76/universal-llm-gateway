"""V1 validate sub-resource on local capability members."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from capability_tree.capability_urls import capability_url
from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import declaration_sha256
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import capabilities as capability_routes
from systems.proxy.routers.api.test_capabilities import _GOOD, _Upstream, _app

pytestmark = pytest.mark.offline

_FIXTURE_STEP = "v1_validate_fixture_v1"


class _ValidateArgs(BaseModel):
    limit: int = Field(default=3, ge=1)


class _ValidateFixtureHandler:
    step_type = _FIXTURE_STEP
    args_model = _ValidateArgs
    mutates = "read"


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


def _client(registry: PipelineRegistry, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    admitted: dict[str, int] = {"n": 0}

    async def _admit_fail(*_args: object, **_kwargs: object) -> JSONResponse:
        admitted["n"] += 1
        raise AssertionError("admit_dispatch must not run on validate")

    monkeypatch.setattr(capability_routes, "admit_dispatch", _admit_fail)
    app = FastAPI()
    app.include_router(capability_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=registry,
        is_pipeline_system_ready=True,
    )
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    app.state.admitted = admitted
    return TestClient(app)


@pytest.fixture(autouse=True)
def _handlers() -> None:
    HandlerRegistry._ensure_initialized()


def test_validate_get_declared_and_undeclared(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        HandlerRegistry.register_class(_ValidateFixtureHandler)
        registry = _registry(root)
        app = FastAPI()
        app.include_router(capability_routes.router, prefix="/api/v1")
        app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
            pipeline_registry=registry,
            is_pipeline_system_ready=True,
        )
        app.dependency_overrides[get_auth_dependency] = lambda: {}
        client = TestClient(app)

        undeclared_url = capability_url("demo", "demo-pipe", "validate")
        declared_url = capability_url("demo", "declared-pipe", "validate")

        u = client.get(undeclared_url)
        assert u.status_code == 200, u.text
        assert u.json()["valid"] is None
        assert u.json()["errors"][0]["msg"] == "no schema yet"
        assert u.json()["declaration_sha256"] is None

        d = client.get(declared_url)
        assert d.status_code == 200, d.text
        assert d.json()["valid"] is True
        assert d.json()["errors"] == []
        expected_hash = declaration_sha256(_ValidateFixtureHandler)
        assert d.json()["declaration_sha256"] == expected_hash
    finally:
        HandlerRegistry._generic_handler_classes.pop(_FIXTURE_STEP, None)


def test_validate_post_payload_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        HandlerRegistry.register_class(_ValidateFixtureHandler)
        registry = _registry(root)
        client = _client(registry, monkeypatch)
        url = capability_url("demo", "declared-pipe", "validate")

        ok = client.post(url, json={"limit": 5})
        assert ok.status_code == 200, ok.text
        assert ok.json()["valid"] is True
        assert ok.json()["errors"] == []

        bad = client.post(url, json={"limit": 0})
        assert bad.status_code == 200, bad.text
        assert bad.json()["valid"] is False
        assert any(
            err.get("type") == "greater_than_equal" for err in bad.json()["errors"]
        )

        undeclared = client.post(
            capability_url("demo", "demo-pipe", "validate"), json={"limit": 1}
        )
        assert undeclared.status_code == 200, undeclared.text
        assert undeclared.json()["valid"] is None
        assert undeclared.json()["errors"][0]["msg"] == "no schema yet"

        assert client.app.state.admitted["n"] == 0  # type: ignore[attr-defined]
    finally:
        HandlerRegistry._generic_handler_classes.pop(_FIXTURE_STEP, None)


def test_validate_post_non_object_is_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe", "validate")
    for body in (b'"text"', b"[]", b"not-json"):
        response = client.post(
            url,
            content=body,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 422, response.text


def test_validate_unknown_member_is_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    response = client.get(capability_url("demo", "missing-pipe", "validate"))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "capability_not_found"


def test_satellite_validate_path_still_relays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def responder(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"valid": True, "errors": []})

    client, _bus = _app(tmp_path, _GOOD, monkeypatch, responder)
    path = "/api/v1/capabilities/observability/recent-failures/validate"
    relayed = client.get(path)
    assert relayed.status_code == 200, relayed.text
    assert seen[-1].endswith("/recent-failures/validate")


def test_member_summary_includes_validate_link(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    from systems.pipeline.registry.capability_source import build_tree

    summary = build_tree(
        SimpleNamespace(pipeline_registry=_registry(root))
    ).members["demo-pipe"].summary
    expected = capability_url("demo", "demo-pipe", "validate")
    assert summary["links"] == {"validate": {"href": expected}}
    assert summary["steps"] == 1


def test_member_get_links_validate_legacy_keys_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        HandlerRegistry.register_class(_ValidateFixtureHandler)
        registry = _registry(root)
        app = FastAPI()
        app.include_router(capability_routes.router, prefix="/api/v1")
        app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
            pipeline_registry=registry,
            is_pipeline_system_ready=True,
        )
        app.dependency_overrides[get_auth_dependency] = lambda: {}
        client = TestClient(app)
        response = client.get("/api/v1/capabilities/demo/declared-pipe")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["links"]["validate"]["href"] == capability_url(
            "demo", "declared-pipe", "validate"
        )
        assert body["mutates"] == "read"
        assert "limit" in body["args_schema"]["properties"]
    finally:
        HandlerRegistry._generic_handler_classes.pop(_FIXTURE_STEP, None)