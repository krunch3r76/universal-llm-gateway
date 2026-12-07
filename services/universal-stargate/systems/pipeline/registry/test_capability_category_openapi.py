"""D1: per-category OpenAPI document builder and registry guards."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Generic, TypeVar

import capability_tree.capability_urls as capability_urls
import pytest
from capability_tree.capability_urls import capability_url
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, RootModel

from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.capability_source import build_tree
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import (
    CategoryOpenApiBuildError,
    build_category_openapi_document,
    category_openapi_href,
    openapi_component_key,
)
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import capabilities as capability_routes

pytestmark = pytest.mark.offline

_FIXTURE_STEP = "d1_openapi_fixture_v1"
_NESTED_STEP = "d1_nested_openapi_fixture_v1"
_RECURSIVE_STEP = "d1_recursive_openapi_fixture_v1"
_GENERIC_STEP = "d1_generic_openapi_fixture_v1"
_COLLISION_STEP_A = "d1_collision_a_fixture_v1"
_COLLISION_STEP_B = "d1_collision_b_fixture_v1"
_CHARSET_STEP = "d1_charset_openapi_fixture_v1"
_ENCODE_COLLISION_STEP_A = "d1_encode_collision_a_fixture_v1"
_ENCODE_COLLISION_STEP_B = "d1_encode_collision_b_fixture_v1"
_ROOT_OVER_BASE_STEP = "d1_root_over_base_openapi_fixture_v1"

_OAS_COMPONENT_KEY_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_DEFS_POINTER_TRAP_TEXT = "prose only: #/$defs/TrapModel is not a ref"


class _FixtureArgs(BaseModel):
    limit: int = 3


class _OpenApiFixtureHandler:
    step_type = _FIXTURE_STEP
    args_model = _FixtureArgs
    mutates = "read"


class _NestedInner(BaseModel):
    x: int


class _NestedArgs(BaseModel):
    inner: _NestedInner


class _NestedOpenApiHandler:
    step_type = _NESTED_STEP
    args_model = _NestedArgs
    mutates = "read"


class _RootOverBaseArgs(RootModel[_NestedInner]):
    pass


class _RootOverBaseOpenApiHandler:
    step_type = _ROOT_OVER_BASE_STEP
    args_model = _RootOverBaseArgs
    mutates = "read"


class _RecursiveNode(BaseModel):
    value: int
    children: list[_RecursiveNode] = []


_RecursiveNode.model_rebuild()


class _RecursiveOpenApiHandler:
    step_type = _RECURSIVE_STEP
    args_model = _RecursiveNode
    mutates = "read"


T = TypeVar("T")


class _GenericBox(BaseModel, Generic[T]):  # noqa: UP046
    value: T


class _GenericArgs(_GenericBox[_NestedInner]):
    pass


class _GenericOpenApiHandler:
    step_type = _GENERIC_STEP
    args_model = _GenericArgs
    mutates = "read"


def _collision_args_model(field_name: str, annotation: type) -> type[BaseModel]:
    shared = type("Shared", (BaseModel,), {"__annotations__": {field_name: annotation}})
    return type("Args", (BaseModel,), {"__annotations__": {"nested": shared}})


class _CollisionHandlerA:
    step_type = _COLLISION_STEP_A
    args_model = _collision_args_model("a", int)
    mutates = "read"


class _CollisionHandlerB:
    step_type = _COLLISION_STEP_B
    args_model = _collision_args_model("b", str)
    mutates = "read"


class _TrapInner(BaseModel):
    value: int = 1


class _CharsetTrapArgs(BaseModel):
    note: str = _DEFS_POINTER_TRAP_TEXT
    inner: _TrapInner


class _CharsetOpenApiHandler:
    step_type = _CHARSET_STEP
    args_model = _CharsetTrapArgs
    mutates = "read"


class _EncodeCollisionHandlerA:
    step_type = _ENCODE_COLLISION_STEP_A
    args_model = _collision_args_model("a", int)
    mutates = "read"


class _EncodeCollisionHandlerB:
    step_type = _ENCODE_COLLISION_STEP_B
    args_model = _collision_args_model("b", str)
    mutates = "read"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf-8")


def _declared_yaml(pipeline_id: str, step_type: str, *, category: str = "demo") -> str:
    return f"""
schema_version: 6
id: {pipeline_id}
version: "1.0"
type: demo
category: {category}
output: only
steps:
  - name: only
    type: {step_type}
"""


def _write_minimal_root(root: Path) -> None:
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(
        root / "categories.yaml",
        "categories:\n  demo:\n    description: demo category\n",
    )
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


def _register(handler_class: type) -> None:
    HandlerRegistry.register_class(handler_class)


def _unregister(step_type: str) -> None:
    from systems.pipeline.core.domain_router import get_domain_router

    HandlerRegistry._generic_handler_classes.pop(step_type, None)
    get_domain_router()._generic_handler_classes.pop(step_type, None)


def _decode_pointer_part(part: str) -> str:
    return part.replace("~1", "/").replace("~0", "~")


def _resolve_ref(document: dict[str, Any], ref: str) -> Any:
    assert ref.startswith("#/"), ref
    parts = [_decode_pointer_part(p) for p in ref[2:].split("/")]
    node: Any = document
    for part in parts:
        node = node[part]
    return node


def _collect_refs(node: Any) -> list[str]:
    refs: list[str] = []
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            refs.append(ref)
        for value in node.values():
            refs.extend(_collect_refs(value))
    elif isinstance(node, list):
        for item in node:
            refs.extend(_collect_refs(item))
    return refs


def assert_document_refs_resolve(document: dict[str, Any]) -> None:
    for ref in _collect_refs(document):
        _resolve_ref(document, ref)


def test_empty_paths_document_for_undeclared_only_category(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    registry = _registry(root)
    doc = build_category_openapi_document(
        registry.pipelines,
        "demo",
        "demo category",
    )
    assert doc["openapi"] == "3.1.0"
    assert doc["info"] == {
        "title": "demo",
        "description": "demo category",
        "version": "1",
    }
    assert doc["paths"] == {}
    assert "components" not in doc


def test_declared_member_validate_operation_in_document(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "declared.yaml", _declared_yaml("declared-pipe", _FIXTURE_STEP))
    try:
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        validate_href = capability_url("demo", "declared-pipe", "validate")
        assert set(doc["paths"]) == {validate_href}
        op = doc["paths"][validate_href]["post"]
        assert op["operationId"] == "declared-pipe_validate"
        schema = op["requestBody"]["content"]["application/json"]["schema"]
        assert schema["type"] == "object"
        assert_document_refs_resolve(doc)
    finally:
        _unregister(_FIXTURE_STEP)


def test_nested_recursive_and_generic_schemas_resolve(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "nested.yaml", _declared_yaml("nested-pipe", _NESTED_STEP))
    _write(domain / "recursive.yaml", _declared_yaml("recursive-pipe", _RECURSIVE_STEP))
    _write(domain / "generic.yaml", _declared_yaml("generic-pipe", _GENERIC_STEP))
    try:
        _register(_NestedOpenApiHandler)
        _register(_RecursiveOpenApiHandler)
        _register(_GenericOpenApiHandler)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        schemas = doc["components"]["schemas"]
        assert openapi_component_key("nested-pipe", "_NestedInner") in schemas
        assert openapi_component_key("recursive-pipe", "_RecursiveNode") in schemas
        assert any(k.startswith("generic-pipe__") for k in schemas)
        assert_document_refs_resolve(doc)
    finally:
        for step in (_NESTED_STEP, _RECURSIVE_STEP, _GENERIC_STEP):
            _unregister(step)


def test_root_model_over_base_model_document_resolves(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "root-base.yaml",
        _declared_yaml("root-base-pipe", _ROOT_OVER_BASE_STEP),
    )
    try:
        _register(_RootOverBaseOpenApiHandler)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        validate_href = capability_url("demo", "root-base-pipe", "validate")
        assert validate_href in doc["paths"]
        op = doc["paths"][validate_href]["post"]
        request_schema = op["requestBody"]["content"]["application/json"]["schema"]
        assert request_schema["$ref"] == (
            "#/components/schemas/"
            + openapi_component_key("root-base-pipe", "_NestedInner")
        )
        schemas = doc.get("components", {}).get("schemas", {})
        assert openapi_component_key("root-base-pipe", "_NestedInner") in schemas
        assert_document_refs_resolve(doc)
    finally:
        _unregister(_ROOT_OVER_BASE_STEP)


def test_two_members_same_model_name_both_prefixed(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "a.yaml", _declared_yaml("pipe-a", _COLLISION_STEP_A))
    _write(domain / "b.yaml", _declared_yaml("pipe-b", _COLLISION_STEP_B))
    try:
        _register(_CollisionHandlerA)
        _register(_CollisionHandlerB)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        schemas = doc["components"]["schemas"]
        key_a = openapi_component_key("pipe-a", "Shared")
        key_b = openapi_component_key("pipe-b", "Shared")
        assert key_a in schemas
        assert key_b in schemas
        assert schemas[key_a] != schemas[key_b]
        assert key_a != key_b
        assert len(doc["paths"]) == 2
        assert_document_refs_resolve(doc)
    finally:
        _unregister(_COLLISION_STEP_A)
        _unregister(_COLLISION_STEP_B)


def test_reserved_pipeline_id_openapi_json_refused_at_load(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "bad.yaml",
        _declared_yaml("openapi.json", _FIXTURE_STEP),
    )
    try:
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)
        assert "openapi.json" not in registry.pipelines
        skip = next(
            row
            for row in registry.catalog_skips
            if row["pipeline_id"] == "openapi.json"
        )
        assert skip["reason"] == "invalid_pipeline_id"
        assert skip["detail"] == "reserved_capability_member_segment"
    finally:
        _unregister(_FIXTURE_STEP)


def test_document_route_build_failure_returns_stated_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    registry = _registry(root)

    def _boom(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise CategoryOpenApiBuildError(
            "category_openapi_build_failed",
            "Failed to build OpenAPI for member 'demo-pipe'",
        )

    monkeypatch.setattr(
        capability_routes,
        "build_category_openapi_document",
        _boom,
    )
    app = FastAPI()
    app.include_router(capability_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=registry,
        is_pipeline_system_ready=True,
    )
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    client = TestClient(app)
    resp = client.get("/api/v1/capabilities/demo/openapi.json")
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"]["code"] == "category_openapi_build_failed"


def test_link_headers_listing_and_member_get(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)
        app = FastAPI()
        app.include_router(capability_routes.router, prefix="/api/v1")
        app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
            pipeline_registry=registry,
            is_pipeline_system_ready=True,
        )
        app.dependency_overrides[get_auth_dependency] = lambda: {}
        client = TestClient(app)

        listing = client.get("/api/v1/capabilities/demo")
        assert listing.status_code == 200
        assert (
            f'<{category_openapi_href("demo")}>; rel="service-desc"'
            in listing.headers["link"]
        )

        member = client.get("/api/v1/capabilities/demo/declared-pipe")
        assert member.status_code == 200
        link = member.headers["link"]
        assert 'rel="canonical"' in link
        assert 'rel="service-desc"' in link
        assert category_openapi_href("demo") in link

        monkeypatch_prefix = "/alt-root/capabilities"
        capability_urls.CAPABILITIES_API_PREFIX = monkeypatch_prefix
        try:
            listing_alt = client.get("/api/v1/capabilities/demo")
            href = f"{monkeypatch_prefix}/demo/openapi.json"
            assert f'<{href}>; rel="service-desc"' in listing_alt.headers["link"]
            member_alt = client.get("/api/v1/capabilities/demo/declared-pipe")
            assert href in member_alt.headers["link"]
        finally:
            capability_urls.CAPABILITIES_API_PREFIX = "/api/v1/capabilities"
    finally:
        _unregister(_FIXTURE_STEP)


def test_openapi_json_route_returns_built_document(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    registry = _registry(root)
    app = FastAPI()
    app.include_router(capability_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=registry,
        is_pipeline_system_ready=True,
    )
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    client = TestClient(app)
    resp = client.get("/api/v1/capabilities/demo/openapi.json")
    assert resp.status_code == 200
    doc = resp.json()
    assert doc["paths"] == {}
    assert_document_refs_resolve(doc)


def test_assert_all_refs_helper_resolves_sample_document() -> None:
    sample = {
        "components": {
            "schemas": {
                "a": {
                    "type": "object",
                    "properties": {"b": {"$ref": "#/components/schemas/b"}},
                },
                "b": {"type": "string"},
            }
        },
        "paths": {
            "/x": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/a"}
                            }
                        }
                    }
                }
            }
        },
    }
    assert_document_refs_resolve(sample)


def test_category_build_error_from_handler_declarations(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "declared.yaml", _declared_yaml("declared-pipe", _FIXTURE_STEP))
    try:
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)

        import systems.pipeline.registry.handler_declarations as decl_mod

        original = decl_mod._member_prefixed_openapi_schemas

        def _raise(*_a: object, **_k: object) -> tuple[dict[str, Any], dict[str, Any]]:
            raise ValueError("schema failed")

        decl_mod._member_prefixed_openapi_schemas = _raise
        try:
            with pytest.raises(CategoryOpenApiBuildError) as exc_info:
                build_category_openapi_document(registry.pipelines, "demo", "d")
            assert exc_info.value.code == "category_openapi_build_failed"
        finally:
            decl_mod._member_prefixed_openapi_schemas = original
    finally:
        _unregister(_FIXTURE_STEP)


def test_describe_summary_unchanged_after_document_builder(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "declared.yaml", _declared_yaml("declared-pipe", _FIXTURE_STEP))
    try:
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)
        before = dict(
            build_tree(SimpleNamespace(pipeline_registry=registry))
            .members["declared-pipe"]
            .summary
        )
        build_category_openapi_document(registry.pipelines, "demo", "d")
        after = dict(
            build_tree(SimpleNamespace(pipeline_registry=registry))
            .members["declared-pipe"]
            .summary
        )
        assert before == after
    finally:
        _unregister(_FIXTURE_STEP)


def test_charset_member_id_oas_safe_component_keys_and_refs_resolve(
    tmp_path: Path,
) -> None:
    pipeline_id = "pipe@name:with/slash"
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "charset.yaml", _declared_yaml(pipeline_id, _CHARSET_STEP))
    try:
        _register(_CharsetOpenApiHandler)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        schemas = doc.get("components", {}).get("schemas", {})
        assert schemas, "expected component schemas for charset fixture"
        for key in schemas:
            assert _OAS_COMPONENT_KEY_RE.fullmatch(key), key
        assert_document_refs_resolve(doc)
        validate_href = capability_url("demo", pipeline_id, "validate")
        op_schema = doc["paths"][validate_href]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        note_default = op_schema["properties"]["note"]["default"]
        assert note_default == _DEFS_POINTER_TRAP_TEXT
    finally:
        _unregister(_CHARSET_STEP)


def test_build_failure_listing_and_member_get_still_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)

        def _boom(*_args: object, **_kwargs: object) -> dict[str, Any]:
            raise CategoryOpenApiBuildError(
                "category_openapi_build_failed",
                "Failed to build OpenAPI for member 'demo-pipe'",
            )

        monkeypatch.setattr(
            capability_routes,
            "build_category_openapi_document",
            _boom,
        )
        app = FastAPI()
        app.include_router(capability_routes.router, prefix="/api/v1")
        app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
            pipeline_registry=registry,
            is_pipeline_system_ready=True,
        )
        app.dependency_overrides[get_auth_dependency] = lambda: {}
        client = TestClient(app)

        doc_resp = client.get("/api/v1/capabilities/demo/openapi.json")
        assert doc_resp.status_code == 503
        assert doc_resp.json()["error"]["code"] == "category_openapi_build_failed"

        listing = client.get("/api/v1/capabilities/demo")
        assert listing.status_code == 200
        assert (
            f'<{category_openapi_href("demo")}>; rel="service-desc"'
            in listing.headers["link"]
        )

        member = client.get("/api/v1/capabilities/demo/declared-pipe")
        assert member.status_code == 200
        link = member.headers["link"]
        assert 'rel="canonical"' in link
        assert 'rel="service-desc"' in link
        assert category_openapi_href("demo") in link
    finally:
        _unregister(_FIXTURE_STEP)


def test_encoding_collision_same_component_segment_raises(
    tmp_path: Path,
) -> None:
    """Ids ``a/b`` and the literal encoded segment must not merge different schemas."""
    from systems.pipeline.registry.handler_declarations import _oas_component_segment

    literal_id = _oas_component_segment("a/b")
    assert literal_id == "enc_a_2fb"
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "slash.yaml", _declared_yaml("a/b", _ENCODE_COLLISION_STEP_A))
    _write(
        domain / "literal.yaml",
        _declared_yaml(literal_id, _ENCODE_COLLISION_STEP_B),
    )
    try:
        _register(_EncodeCollisionHandlerA)
        _register(_EncodeCollisionHandlerB)
        registry = _registry(root)
        with pytest.raises(CategoryOpenApiBuildError) as exc_info:
            build_category_openapi_document(registry.pipelines, "demo", "d")
        assert exc_info.value.code == "category_openapi_build_failed"
        assert "Conflicting component schema" in exc_info.value.message
    finally:
        _unregister(_ENCODE_COLLISION_STEP_A)
        _unregister(_ENCODE_COLLISION_STEP_B)


def test_verbatim_empty_category_document_json(tmp_path: Path) -> None:
    """Fixture document kept stable for dispatch closeout quoting."""
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    registry = _registry(root)
    doc = build_category_openapi_document(
        registry.pipelines,
        "demo",
        "demo category",
    )
    assert json.dumps(doc, sort_keys=True) == json.dumps(
        {
            "openapi": "3.1.0",
            "info": {
                "title": "demo",
                "description": "demo category",
                "version": "1",
            },
            "paths": {},
        },
        sort_keys=True,
    )
