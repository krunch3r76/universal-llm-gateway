"""V1 validate sub-resource on local capability members."""

from __future__ import annotations

import hashlib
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
from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError

from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import declaration_sha256
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import capabilities as capability_routes
from systems.proxy.routers.api.test_capabilities import _GOOD, _app

pytestmark = pytest.mark.offline

_FIXTURE_STEP = "v1_validate_fixture_v1"
_FIXTURE_STEP_VAL_ERROR = "v1_validate_val_error_fixture_v1"
_FIXTURE_STEP_TYPE_ERROR = "v1_validate_type_error_fixture_v1"
_FIXTURE_STEP_UNSERIAL_CTX = "v1_validate_unserial_ctx_fixture_v1"
_FIXTURE_STEP_EXC_CTX = "v1_validate_exc_ctx_fixture_v1"
_FIXTURE_STEP_REQUIRED_STR = "v1_validate_required_str_fixture_v1"
_BAD_MUTATES_STEP = "v1_validate_bad_mutates_fixture_v1"

_VALIDATE_ARGS_SCHEMA_LITERAL: dict[str, Any] = {
    "properties": {
        "limit": {
            "default": 3,
            "minimum": 1,
            "title": "Limit",
            "type": "integer",
        }
    },
    "title": "_ValidateArgs",
    "type": "object",
}


def _literal_paths_for_declared_pipe() -> dict[str, Any]:
    validate_href = capability_url("demo", "declared-pipe", "validate")
    return {
        validate_href: {
            "post": {
                "operationId": "declared-pipe_validate",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": _VALIDATE_ARGS_SCHEMA_LITERAL,
                        }
                    },
                },
                "responses": {"200": {"description": "validation answer"}},
            }
        }
    }


class _ValidateArgs(BaseModel):
    limit: int = Field(default=3, ge=1)


class _ValidateArgsRaiseValueError(BaseModel):
    limit: int

    @field_validator("limit")
    @classmethod
    def _check_limit(cls, value: int) -> int:
        raise ValueError("intentional value error")


class _ValidateArgsRaiseTypeError(BaseModel):
    limit: int

    @field_validator("limit")
    @classmethod
    def _check_limit(cls, value: int) -> int:
        raise TypeError("intentional type error")


class _ValidateArgsUnserializableCtx(BaseModel):
    limit: int

    @field_validator("limit")
    @classmethod
    def _check_limit(cls, value: int) -> int:
        raise PydanticCustomError("custom", "bad", {"k": {("t",): 1}})


class _ValidateArgsExcCtx(BaseModel):
    limit: int

    @field_validator("limit")
    @classmethod
    def _check_limit(cls, value: int) -> int:
        raise PydanticCustomError(
            "custom", "bad", {"k": RuntimeError("SECRET_EXCEPTION_TEXT")}
        )


class _ValidateArgsRequiredStr(BaseModel):
    name: str


class _ValidateFixtureHandler:
    step_type = _FIXTURE_STEP
    args_model = _ValidateArgs
    mutates = "read"


class _ValidateValueErrorHandler:
    step_type = _FIXTURE_STEP_VAL_ERROR
    args_model = _ValidateArgsRaiseValueError
    mutates = "read"


class _ValidateTypeErrorHandler:
    step_type = _FIXTURE_STEP_TYPE_ERROR
    args_model = _ValidateArgsRaiseTypeError
    mutates = "read"


class _ValidateUnserializableCtxHandler:
    step_type = _FIXTURE_STEP_UNSERIAL_CTX
    args_model = _ValidateArgsUnserializableCtx
    mutates = "read"


class _ValidateExcCtxHandler:
    step_type = _FIXTURE_STEP_EXC_CTX
    args_model = _ValidateArgsExcCtx
    mutates = "read"


class _ValidateRequiredStrHandler:
    step_type = _FIXTURE_STEP_REQUIRED_STR
    args_model = _ValidateArgsRequiredStr
    mutates = "read"


class _BadMutatesHandler:
    step_type = _BAD_MUTATES_STEP
    mutates = "invalid-value"  # type: ignore[assignment]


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
        _unregister(_FIXTURE_STEP)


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
        _unregister(_FIXTURE_STEP)


def test_validate_post_lone_surrogate_in_value_returns_200_utf8_safe(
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
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "declared-pipe", "validate")
        response = client.post(
            url,
            content=b'{"limit": "\\ud800"}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 200, response.text
        response.content.decode("utf-8")
        assert response.json()["valid"] is False
    finally:
        _unregister(_FIXTURE_STEP)


def test_validate_post_lone_surrogate_dict_key_returns_200_valid_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "required-str.yaml",
        _declared_yaml("required-str-pipe", _FIXTURE_STEP_REQUIRED_STR),
    )
    try:
        HandlerRegistry.register_class(_ValidateRequiredStrHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "required-str-pipe", "validate")
        response = client.post(
            url,
            content=b'{"\\ud800": 1}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["valid"] is False
    finally:
        _unregister(_FIXTURE_STEP_REQUIRED_STR)


def test_validate_resolve_member_declaration_failure_returns_valid_null(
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
        import systems.pipeline.registry.handler_declarations as decl_mod

        def _boom(_pipeline: object) -> tuple[None, None]:
            raise RuntimeError("declaration resolution failed")

        monkeypatch.setattr(decl_mod, "resolve_member_declaration", _boom)
        url = capability_url("demo", "declared-pipe", "validate")
        get_resp = client.get(url)
        assert get_resp.status_code == 200, get_resp.text
        assert get_resp.json()["valid"] is None
        assert get_resp.json()["errors"][0]["msg"] == "no schema yet"
        post_resp = client.post(url, json={"name": "x"})
        assert post_resp.status_code == 200, post_resp.text
        assert post_resp.json()["valid"] is None
    finally:
        _unregister(_FIXTURE_STEP)


def test_validate_post_non_finite_json_number_returns_200_with_string_input(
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

        nan_resp = client.post(
            url,
            content=b'{"limit": NaN}',
            headers={"content-type": "application/json"},
        )
        assert nan_resp.status_code == 200, nan_resp.text
        nan_body = nan_resp.json()
        assert nan_body["valid"] is False
        assert any(err.get("input") == "NaN" for err in nan_body["errors"])

        inf_resp = client.post(
            url,
            content=b'{"limit": Infinity}',
            headers={"content-type": "application/json"},
        )
        assert inf_resp.status_code == 200, inf_resp.text
        inf_body = inf_resp.json()
        assert inf_body["valid"] is False
        assert any(err.get("input") == "Infinity" for err in inf_body["errors"])
    finally:
        _unregister(_FIXTURE_STEP)


def test_validate_post_field_validator_value_error_is_json_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "val-error.yaml",
        _declared_yaml("val-error-pipe", _FIXTURE_STEP_VAL_ERROR),
    )
    try:
        HandlerRegistry.register_class(_ValidateValueErrorHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "val-error-pipe", "validate")
        response = client.post(url, json={"limit": 1})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["valid"] is False
        assert body["errors"]
        json.dumps(body["errors"])
        assert any(err.get("type") == "value_error" for err in body["errors"])
    finally:
        _unregister(_FIXTURE_STEP_VAL_ERROR)


def test_validate_post_unserializable_validation_errors_returns_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "unserial-ctx.yaml",
        _declared_yaml("unserial-ctx-pipe", _FIXTURE_STEP_UNSERIAL_CTX),
    )
    try:
        HandlerRegistry.register_class(_ValidateUnserializableCtxHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "unserial-ctx-pipe", "validate")
        response = client.post(url, json={"limit": 1})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["valid"] is False
        assert body["errors"][0]["type"] == "errors_unserializable"
    finally:
        _unregister(_FIXTURE_STEP_UNSERIAL_CTX)


def test_validate_post_exception_object_in_ctx_does_not_echo_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "exc-ctx.yaml",
        _declared_yaml("exc-ctx-pipe", _FIXTURE_STEP_EXC_CTX),
    )
    try:
        HandlerRegistry.register_class(_ValidateExcCtxHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "exc-ctx-pipe", "validate")
        response = client.post(url, json={"limit": 1})
        assert response.status_code == 200, response.text
        assert response.json()["valid"] is False
        assert "SECRET_EXCEPTION_TEXT" not in response.text
        assert "RuntimeError" in response.text
    finally:
        _unregister(_FIXTURE_STEP_EXC_CTX)


def test_validate_post_field_validator_type_error_returns_validator_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "type-error.yaml",
        _declared_yaml("type-error-pipe", _FIXTURE_STEP_TYPE_ERROR),
    )
    try:
        HandlerRegistry.register_class(_ValidateTypeErrorHandler)
        client = _client(_registry(root), monkeypatch)
        url = capability_url("demo", "type-error-pipe", "validate")
        response = client.post(url, json={"limit": 1})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["valid"] is False
        assert body["errors"] == [
            {
                "type": "validator_raised",
                "msg": "args validator raised an unexpected error",
            }
        ]
    finally:
        _unregister(_FIXTURE_STEP_TYPE_ERROR)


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
    invalid_json = client.post(
        url,
        content=b"not-json",
        headers={"content-type": "application/json"},
    )
    assert "Expecting value" not in invalid_json.text


def test_validate_unknown_member_is_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    response = client.get(capability_url("demo", "missing-pipe", "validate"))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "capability_not_found"


def test_validate_wrong_category_redirects_before_vocab_404(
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
        client = _client(_registry(root), monkeypatch)
        mismatched = "/api/v1/capabilities/wrongcat/declared-pipe/validate"
        expected = capability_url("demo", "declared-pipe", "validate")
        get_resp = client.get(mismatched, follow_redirects=False)
        assert get_resp.status_code == 308, get_resp.text
        assert get_resp.headers["location"].endswith(expected)
        post_resp = client.post(
            mismatched, json={"limit": 1}, follow_redirects=False
        )
        assert post_resp.status_code == 308, post_resp.text
        assert post_resp.headers["location"].endswith(expected)
    finally:
        _unregister(_FIXTURE_STEP)


def test_validate_skipped_member_returns_capability_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "bad.yaml",
        _declared_yaml("bad-pipe", _BAD_MUTATES_STEP),
    )
    try:
        HandlerRegistry.register_class(_BadMutatesHandler)
        registry = _registry(root)
        assert "bad-pipe" not in registry.pipelines
        client = _client(registry, monkeypatch)
        url = capability_url("demo", "bad-pipe", "validate")
        skipped_get = client.get(url)
        assert skipped_get.status_code == 404, skipped_get.text
        assert skipped_get.json()["error"]["code"] == "capability_skipped"
        skipped_post = client.post(url, json={})
        assert skipped_post.status_code == 404, skipped_post.text
        assert skipped_post.json()["error"]["code"] == "capability_skipped"
    finally:
        _unregister(_BAD_MUTATES_STEP)


def test_validate_put_and_delete_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    client = _client(_registry(root), monkeypatch)
    url = capability_url("demo", "demo-pipe", "validate")
    deleted = client.delete(url)
    assert deleted.status_code == 405
    assert deleted.json()["code"] == "method_not_allowed"
    put = client.put(url, json={})
    assert put.status_code == 405


def test_validate_not_ready_is_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    registry = _registry(root)
    app = FastAPI()
    app.include_router(capability_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=registry,
        is_pipeline_system_ready=False,
    )
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    client = TestClient(app)
    url = capability_url("demo", "demo-pipe", "validate")
    blocked_get = client.get(url)
    assert blocked_get.status_code == 503, blocked_get.text
    assert blocked_get.json()["error"]["code"] == "pipeline_system_unavailable"
    blocked_post = client.post(url, json={"limit": 1})
    assert blocked_post.status_code == 503, blocked_post.text
    assert blocked_post.json()["error"]["code"] == "pipeline_system_unavailable"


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
        validate_href = capability_url("demo", "declared-pipe", "validate")
        schema = body["paths"][validate_href]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        expected_schema = _ValidateArgs.model_json_schema()
        assert schema == expected_schema
        assert body["paths"] == _literal_paths_for_declared_pipe()
        assert "limit" in schema["properties"]
        assert "args_schema" not in body
        payload = {
            "args_model_schema": _VALIDATE_ARGS_SCHEMA_LITERAL,
            "mutates": "read",
            "end_states": None,
            "next": None,
            "depends_on_surfaces": None,
        }
        expected_sha = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        assert body["declaration_sha256"] == expected_sha
    finally:
        _unregister(_FIXTURE_STEP)
