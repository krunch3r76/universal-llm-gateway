"""D1: per-category OpenAPI document builder and registry guards."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Generic, TypeVar

import capability_tree.capability_urls as capability_urls
import pytest
from admission_common.result_evidence import (
    FLEET_COMPONENT_KEYS,
    ResultEvidenceResult,
    shared_component_schemas,
)
from capability_tree.capability_urls import capability_url
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, RootModel

from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.capability_source import build_tree
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import (
    CategoryOpenApiBuildError,
    _member_result_openapi_components,
    build_category_openapi_document,
    category_openapi_href,
    declaration_sha256,
    openapi_component_key,
    openapi_component_key_parts,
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
_SEPARATOR_COLLISION_STEP_A = "d1_separator_collision_a_fixture_v1"
_SEPARATOR_COLLISION_STEP_B = "d1_separator_collision_b_fixture_v1"
_ROOT_OVER_BASE_STEP = "d1_root_over_base_openapi_fixture_v1"
_RESULT_EVIDENCE_OPENAPI_STEP = "i5_result_evidence_openapi_fixture_v1"

_OAS_COMPONENT_KEY_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_FLEET_COMPONENT_KEY_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_DEFS_POINTER_TRAP_TEXT = "prose only: #/$defs/TrapModel is not a ref"


class _FixtureArgs(BaseModel):
    limit: int = 3


class _OpenApiFixtureHandler:
    step_type = _FIXTURE_STEP
    args_model = _FixtureArgs
    mutates = "read"


class _ResultEvidenceOpenApiMemberResult(ResultEvidenceResult):
    """Minimal declaring member result model for I5 category OpenAPI tests."""


class _ResultEvidenceOpenApiHandler:
    step_type = _RESULT_EVIDENCE_OPENAPI_STEP
    args_model = _FixtureArgs
    mutates = "read"
    result_model = _ResultEvidenceOpenApiMemberResult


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


def _separator_collision_args_model(
    model_name: str, field: str, annotation: type
) -> type[BaseModel]:
    inner = type(model_name, (BaseModel,), {"__annotations__": {field: annotation}})
    return type("Args", (BaseModel,), {"__annotations__": {"nested": inner}})


class _SeparatorCollisionHandlerA:
    step_type = _SEPARATOR_COLLISION_STEP_A
    args_model = _separator_collision_args_model("C", "a", int)
    mutates = "read"


class _SeparatorCollisionHandlerB:
    step_type = _SEPARATOR_COLLISION_STEP_B
    args_model = _separator_collision_args_model("b__C", "b", str)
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


def test_encoding_collision_members_both_prefixed_distinct_keys(
    tmp_path: Path,
) -> None:
    """``a/b`` and literal ``enc_a_2fb`` members stay distinct under injective keys."""
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "slash.yaml", _declared_yaml("a/b", _ENCODE_COLLISION_STEP_A))
    _write(
        domain / "literal.yaml",
        _declared_yaml("enc_a_2fb", _ENCODE_COLLISION_STEP_B),
    )
    try:
        _register(_EncodeCollisionHandlerA)
        _register(_EncodeCollisionHandlerB)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        schemas = doc["components"]["schemas"]
        key_slash = openapi_component_key("a/b", "Shared")
        key_literal = openapi_component_key("enc_a_2fb", "Shared")
        assert key_slash == "a_2fb__Shared"
        assert key_literal == "enc_5fa_5f2fb__Shared"
        assert key_slash in schemas
        assert key_literal in schemas
        assert schemas[key_slash] != schemas[key_literal]
        assert len(doc["paths"]) == 2
        assert_document_refs_resolve(doc)
    finally:
        _unregister(_ENCODE_COLLISION_STEP_A)
        _unregister(_ENCODE_COLLISION_STEP_B)


def test_separator_collision_members_both_in_document(tmp_path: Path) -> None:
    """Old ``a__b``/``C`` vs ``a``/``b__C`` merge now yields distinct component keys."""
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "ab.yaml", _declared_yaml("a__b", _SEPARATOR_COLLISION_STEP_A))
    _write(domain / "a.yaml", _declared_yaml("a", _SEPARATOR_COLLISION_STEP_B))
    try:
        _register(_SeparatorCollisionHandlerA)
        _register(_SeparatorCollisionHandlerB)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        key_ab = openapi_component_key("a__b", "C")
        key_a = openapi_component_key("a", "b__C")
        assert key_ab == "a_5f_5fb__C"
        assert key_a == "a__b_5f_5fC"
        schemas = doc["components"]["schemas"]
        assert schemas[key_ab] != schemas[key_a]
        assert len(doc["paths"]) == 2
        assert_document_refs_resolve(doc)

        app = FastAPI()
        app.include_router(capability_routes.router, prefix="/api/v1")
        app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
            pipeline_registry=registry,
            is_pipeline_system_ready=True,
        )
        app.dependency_overrides[get_auth_dependency] = lambda: {}
        client = TestClient(app)
        resp = client.get("/api/v1/capabilities/demo/openapi.json")
        assert resp.status_code == 200, resp.text
        route_doc = resp.json()
        assert capability_url("demo", "a__b", "validate") in route_doc["paths"]
        assert capability_url("demo", "a", "validate") in route_doc["paths"]
        assert_document_refs_resolve(route_doc)
    finally:
        _unregister(_SEPARATOR_COLLISION_STEP_A)
        _unregister(_SEPARATOR_COLLISION_STEP_B)


_OPENAPI_KEY_ROUND_TRIP_TABLE: list[tuple[str, str]] = [
    ("a__b", "C"),
    ("a", "b__C"),
    ("a/b", "M"),
    ("enc_a_2fb", "M"),
    ("x_", "_y"),
    ("x", "__y"),
    ("plain", "café"),
    ("plain", "𐍈"),
    ("nested-pipe", "Box[int]"),
    ("web-tab-probe", "Args"),
]


def test_openapi_component_key_round_trip_and_alphabet() -> None:
    keys: list[str] = []
    for member_id, model_name in _OPENAPI_KEY_ROUND_TRIP_TABLE:
        key = openapi_component_key(member_id, model_name)
        assert openapi_component_key_parts(key) == (member_id, model_name)
        assert _OAS_COMPONENT_KEY_RE.fullmatch(key), key
        keys.append(key)
    assert len(keys) == len(set(keys))


def test_openapi_component_key_golden_shapes() -> None:
    assert openapi_component_key("pipe-a", "Shared") == "pipe-a__Shared"
    assert openapi_component_key("a/b", "M") == "a_2fb__M"
    assert (
        openapi_component_key("root-base-pipe", "_NestedInner")
        == "root-base-pipe___5fNestedInner"
    )
    assert openapi_component_key("web-tab-probe", "Args") == "web-tab-probe__Args"


@pytest.mark.parametrize(
    "bad_key",
    [
        "_61__Args",
        "a___61__X",
        "bad_5F__M",
        "a/b__M",
        "no-separator",
        "__M",
        "a__",
    ],
)
def test_openapi_component_key_parts_refuses_malformed(bad_key: str) -> None:
    with pytest.raises(ValueError):
        openapi_component_key_parts(bad_key)


def test_openapi_component_key_encoder_refuses_empty_and_surrogate() -> None:
    with pytest.raises(ValueError):
        openapi_component_key("", "Args")
    with pytest.raises(ValueError):
        openapi_component_key("member", "")
    with pytest.raises(ValueError):
        openapi_component_key("bad\ud800", "Args")


def test_openapi_component_key_parts_refuses_invalid_utf8_escape() -> None:
    with pytest.raises(ValueError):
        openapi_component_key_parts("_ff__Args")


def test_document_schema_keys_and_refs_match_oas_alphabet(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "charset.yaml", _declared_yaml("pipe@name:with/slash", _CHARSET_STEP)
    )
    _write(domain / "nested.yaml", _declared_yaml("nested-pipe", _NESTED_STEP))
    try:
        _register(_CharsetOpenApiHandler)
        _register(_NestedOpenApiHandler)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        for key in doc["components"]["schemas"]:
            assert _OAS_COMPONENT_KEY_RE.fullmatch(key), key
        for ref in _collect_refs(doc):
            if ref.startswith("#/components/schemas/"):
                tail = ref.removeprefix("#/components/schemas/")
                assert _OAS_COMPONENT_KEY_RE.fullmatch(tail), tail
    finally:
        _unregister(_CHARSET_STEP)
        _unregister(_NESTED_STEP)


def test_safe_fixture_documents_byte_identical_json(tmp_path: Path) -> None:
    """Members whose ids and model names are OAS-literal stay byte-identical."""
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "a.yaml", _declared_yaml("pipe-a", _COLLISION_STEP_A))
    _write(domain / "b.yaml", _declared_yaml("pipe-b", _COLLISION_STEP_B))
    _write(domain / "declared.yaml", _declared_yaml("declared-pipe", _FIXTURE_STEP))
    try:
        _register(_CollisionHandlerA)
        _register(_CollisionHandlerB)
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        schemas = doc["components"]["schemas"]
        assert "pipe-a__Shared" in schemas
        assert "pipe-b__Shared" in schemas
        canonical = json.dumps(doc, sort_keys=True)
        doc_again = build_category_openapi_document(registry.pipelines, "demo", "d")
        assert json.dumps(doc_again, sort_keys=True) == canonical
    finally:
        _unregister(_COLLISION_STEP_A)
        _unregister(_COLLISION_STEP_B)
        _unregister(_FIXTURE_STEP)


def test_fixture_declaration_sha256_unchanged_by_openapi_key_encoding() -> None:
    """OpenAPI key encoding does not touch declaration payload hashing."""
    expected = {
        _OpenApiFixtureHandler: (
            "ad2e6cb91429ec40271d1e6db916decdcaec6428d2a4641c6e28376f8b8ad8c0"
        ),
        _CollisionHandlerA: (
            "665533a874407b0a59147b62a66080452ee74a614ff2945e761be72ebae7d454"
        ),
        _CollisionHandlerB: (
            "e5d63e77833c7de7e32f53ba07044bb1c69027b844e64bb1bd2563801e815c84"
        ),
        _NestedOpenApiHandler: (
            "28af0edbb5598c1abecaf63b67479d85af9995ad8a75a7a017d3a68232608876"
        ),
        _CharsetOpenApiHandler: (
            "bbed8c8a2d9ca83cf3d1d102e48e319fc47cf3bf9d020be376ce06352747cac8"
        ),
    }
    for handler, digest in expected.items():
        assert declaration_sha256(handler) == digest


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


def test_non_declaring_category_openapi_omits_fleet_keys(tmp_path: Path) -> None:
    """I5.2 / AC7: fleet keys appear only when a member declares ``result_model``."""
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(domain / "declared.yaml", _declared_yaml("declared-pipe", _FIXTURE_STEP))
    try:
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)
        doc = build_category_openapi_document(registry.pipelines, "demo", "d")
        schemas = doc.get("components", {}).get("schemas", {})
        assert not FLEET_COMPONENT_KEYS.intersection(schemas)
    finally:
        _unregister(_FIXTURE_STEP)


def test_result_evidence_category_openapi_ac7(tmp_path: Path) -> None:
    """AC7 / I5: member ``Result``, fleet refs, carve-out, and resolvable document."""
    member_id = "result-evidence-declared-pipe"
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "declared.yaml",
        _declared_yaml(member_id, _RESULT_EVIDENCE_OPENAPI_STEP),
    )
    _write(domain / "plain.yaml", _declared_yaml("declared-pipe", _FIXTURE_STEP))
    try:
        _register(_ResultEvidenceOpenApiHandler)
        _register(_OpenApiFixtureHandler)
        registry = _registry(root)

        doc_no_result = build_category_openapi_document(
            {k: v for k, v in registry.pipelines.items() if k == "declared-pipe"},
            "demo",
            "d",
        )
        doc_full = build_category_openapi_document(registry.pipelines, "demo", "d")

        assert_document_refs_resolve(doc_full)
        schemas = doc_full["components"]["schemas"]

        assert FLEET_COMPONENT_KEYS.issubset(schemas)
        for fleet_key in FLEET_COMPONENT_KEYS:
            assert _FLEET_COMPONENT_KEY_RE.fullmatch(fleet_key)
            with pytest.raises(ValueError):
                openapi_component_key_parts(fleet_key)

        result_key = openapi_component_key(member_id, "Result")
        assert result_key in schemas
        evidence_ref = schemas[result_key]["properties"]["evidence"]["$ref"]
        assert evidence_ref == "#/components/schemas/ResultEvidence"

        prefixed_fleet = openapi_component_key(member_id, "ResultEvidence")
        assert prefixed_fleet not in schemas

        for key in schemas:
            if key in FLEET_COMPONENT_KEYS:
                continue
            openapi_component_key_parts(key)

        assert json.dumps(doc_no_result, sort_keys=True) == json.dumps(
            build_category_openapi_document(
                {k: v for k, v in registry.pipelines.items() if k == "declared-pipe"},
                "demo",
                "d",
            ),
            sort_keys=True,
        )
        assert "ResultEvidence" not in doc_no_result.get("components", {}).get(
            "schemas", {}
        )
    finally:
        _unregister(_RESULT_EVIDENCE_OPENAPI_STEP)
        _unregister(_FIXTURE_STEP)


class _NestedResultDefNameResult(ResultEvidenceResult):
    class Result(BaseModel):  # noqa: N801
        z: int

    item: Result


def test_member_result_openapi_nested_result_def_conflicts_with_root() -> None:
    """F1: a ``$defs`` model named ``Result`` must not silently overwrite the root."""
    with pytest.raises(CategoryOpenApiBuildError) as exc_info:
        _member_result_openapi_components("member-m", _NestedResultDefNameResult)
    assert exc_info.value.code == "category_openapi_build_failed"
    assert "Conflicting component schema" in exc_info.value.message


def test_member_result_openapi_fleet_def_name_schema_conflict_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2: non-matching fleet-named ``$defs`` entries fail at build time."""

    @classmethod
    def _conflicting_schema(cls: type[BaseModel], **_kwargs: object) -> dict[str, Any]:
        _ = cls
        return {
            "type": "object",
            "properties": {"evidence": {"$ref": "#/components/schemas/ResultEvidence"}},
            "$defs": {
                "ObservedFact": {
                    "type": "object",
                    "properties": {"rogue": {"type": "string"}},
                    "required": ["rogue"],
                },
            },
        }

    monkeypatch.setattr(
        _ResultEvidenceOpenApiMemberResult,
        "model_json_schema",
        _conflicting_schema,
    )
    with pytest.raises(CategoryOpenApiBuildError) as exc_info:
        _member_result_openapi_components(
            "member-m", _ResultEvidenceOpenApiMemberResult
        )
    assert exc_info.value.code == "category_openapi_build_failed"
    assert "conflicts with fleet schema" in exc_info.value.message


class _LocalResultEvidenceNameConflictResult(ResultEvidenceResult):
    class ResultEvidence(BaseModel):  # noqa: N801
        z: int

    shadow: ResultEvidence


def test_member_result_openapi_local_result_evidence_name_conflict_raises() -> None:
    """F3: local ``ResultEvidence`` names must carve to fleet or fail closed."""
    with pytest.raises(CategoryOpenApiBuildError) as exc_info:
        _member_result_openapi_components(
            "member-m", _LocalResultEvidenceNameConflictResult
        )
    assert exc_info.value.code == "category_openapi_build_failed"
    assert "conflicts with fleet schema" in exc_info.value.message


def test_member_result_openapi_module_qualified_fleet_def_carves_to_bare_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F3: pydantic-qualified fleet ``$defs`` rewrite to bare fleet component keys."""
    qualified = "admission_common__result_evidence__ResultEvidence"
    fleet_schema = shared_component_schemas()["ResultEvidence"]

    @classmethod
    def _qualified_fleet_schema(
        cls: type[BaseModel], **_kwargs: object
    ) -> dict[str, Any]:
        _ = cls
        return {
            "type": "object",
            "properties": {"evidence": {"$ref": f"#/$defs/{qualified}"}},
            "$defs": {qualified: dict(fleet_schema)},
        }

    monkeypatch.setattr(
        _ResultEvidenceOpenApiMemberResult,
        "model_json_schema",
        _qualified_fleet_schema,
    )
    components = _member_result_openapi_components(
        "member-m", _ResultEvidenceOpenApiMemberResult
    )
    result_key = openapi_component_key("member-m", "Result")
    assert set(components) == {result_key}
    assert (
        components[result_key]["properties"]["evidence"]["$ref"]
        == "#/components/schemas/ResultEvidence"
    )
    for key in components:
        _, model_name = openapi_component_key_parts(key)
        assert "admission_common" not in model_name


def test_member_result_openapi_never_emits_module_qualified_fleet_copy() -> None:
    """No ``member__*admission_common*ResultEvidence`` keys for conforming models."""
    member_id = "result-evidence-declared-pipe"
    components = _member_result_openapi_components(
        member_id, _ResultEvidenceOpenApiMemberResult
    )
    for key in components:
        if key in FLEET_COMPONENT_KEYS:
            continue
        _, model_name = openapi_component_key_parts(key)
        for fleet_key in FLEET_COMPONENT_KEYS:
            assert model_name != fleet_key
            assert not model_name.endswith(f"__{fleet_key}")
            assert "admission_common" not in model_name


def test_member_result_openapi_omits_defs_only_used_by_carved_fleet() -> None:
    """N1: do not emit member components only referenced from carved fleet defs."""
    member_id = "result-evidence-declared-pipe"
    components = _member_result_openapi_components(
        member_id, _ResultEvidenceOpenApiMemberResult
    )
    authority_key = openapi_component_key(member_id, "AuthorityClass")
    assert authority_key not in components
    result_key = openapi_component_key(member_id, "Result")
    assert set(components) == {result_key}
    component_refs = {
        ref.removeprefix("#/components/schemas/")
        for ref in _collect_refs(components)
        if ref.startswith("#/components/schemas/")
    }
    for key in components:
        if key == result_key:
            continue
        assert key in component_refs


def test_reserved_set_first_rejects_non_fleet_non_member_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I5.4: keys outside fleet reserved set and member encoding fail the build."""
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "declared.yaml",
        _declared_yaml("result-evidence-declared-pipe", _RESULT_EVIDENCE_OPENAPI_STEP),
    )
    try:
        _register(_ResultEvidenceOpenApiHandler)
        registry = _registry(root)
        import systems.pipeline.registry.handler_declarations as decl_mod

        original = decl_mod._member_result_openapi_components

        def _inject_bad_key(*args: object, **kwargs: object) -> dict[str, Any]:
            components = original(*args, **kwargs)
            components["not-a-member-key"] = {"type": "object"}
            return components

        monkeypatch.setattr(
            decl_mod, "_member_result_openapi_components", _inject_bad_key
        )
        with pytest.raises(CategoryOpenApiBuildError) as exc_info:
            build_category_openapi_document(registry.pipelines, "demo", "d")
        assert exc_info.value.code == "category_openapi_build_failed"
    finally:
        _unregister(_RESULT_EVIDENCE_OPENAPI_STEP)
