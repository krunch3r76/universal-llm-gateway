"""L1 describe fields on capability member summaries."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import capability_tree.capability_urls as capability_urls
import pytest
from capability_tree.capability_urls import capability_url
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, RootModel

from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.capability_source import build_tree
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import declaration_sha256
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import capabilities as capability_routes

pytestmark = pytest.mark.offline

_FIXTURE_STEP = "l1_describe_fixture_v1"
_REMOVED_N1_SUMMARY_KEY = "args_schema"

_FIXTURE_ARGS_SCHEMA_LITERAL: dict[str, Any] = {
    "properties": {
        "limit": {
            "default": 3,
            "minimum": 1,
            "title": "Limit",
            "type": "integer",
        }
    },
    "title": "_FixtureArgs",
    "type": "object",
}


def _literal_paths_for_member(member_id: str) -> dict[str, Any]:
    validate_href = capability_url("demo", member_id, "validate")
    return {
        validate_href: {
            "post": {
                "operationId": f"{member_id}_validate",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": _FIXTURE_ARGS_SCHEMA_LITERAL,
                        }
                    },
                },
                "responses": {"200": {"description": "validation answer"}},
            }
        }
    }


def _summary_must_not_expose_removed_n1_key(summary: dict[str, Any]) -> None:
    assert _REMOVED_N1_SUMMARY_KEY not in summary


class _FixtureArgs(BaseModel):
    limit: int = Field(default=3, ge=1)


class _DescribeFixtureHandler:
    step_type = _FIXTURE_STEP
    args_model = _FixtureArgs
    mutates = "read"


class _MutatesOnlyHandler:
    step_type = "l1_mutates_only_fixture_v1"
    mutates = "read"


class _BadMutatesHandler:
    step_type = "l1_bad_mutates_fixture_v1"
    mutates = "invalid-value"  # type: ignore[assignment]


class _BadSchemaArgs(BaseModel):
    f: Callable[[], int] = lambda: 1  # type: ignore[assignment]


class _BadSchemaHandler:
    step_type = "l1_bad_schema_fixture_v1"
    args_model = _BadSchemaArgs


class _ListRootArgs(RootModel[list[int]]):
    pass


class _ListRootArgsHandler:
    step_type = "l1_list_root_args_fixture_v1"
    args_model = _ListRootArgs
    mutates = "read"


class _ScalarRootArgs(RootModel[int]):
    pass


class _ScalarRootArgsHandler:
    step_type = "l1_scalar_root_args_fixture_v1"
    args_model = _ScalarRootArgs
    mutates = "read"


class _NestedInnerArgs(BaseModel):
    x: int


class _NestedArgs(BaseModel):
    inner: _NestedInnerArgs


class _NestedArgsHandler:
    step_type = "l1_nested_args_fixture_v1"
    args_model = _NestedArgs
    mutates = "read"


class _RecursiveArgs(BaseModel):
    value: int
    children: list[_RecursiveArgs] = []


_RecursiveArgs.model_rebuild()


class _RecursiveArgsHandler:
    step_type = "l1_recursive_args_fixture_v1"
    args_model = _RecursiveArgs
    mutates = "read"


class _RootOverBaseArgs(RootModel[_NestedInnerArgs]):
    pass


class _RootOverBaseArgsHandler:
    step_type = "l1_root_over_base_args_fixture_v1"
    args_model = _RootOverBaseArgs
    mutates = "read"


class _ListRecursiveRootArgs(RootModel[list[_RecursiveArgs]]):
    pass


class _ListRecursiveRootArgsHandler:
    step_type = "l1_list_recursive_root_args_fixture_v1"
    args_model = _ListRecursiveRootArgs
    mutates = "read"


@pytest.fixture(autouse=True)
def _handlers() -> None:
    HandlerRegistry._ensure_initialized()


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


def _two_step_declared_yaml(pipeline_id: str, step_type: str) -> str:
    return f"""
schema_version: 6
id: {pipeline_id}
version: "1.0"
type: demo
category: demo
output: second
steps:
  - name: first
    type: {step_type}
  - name: second
    type: {step_type}
    depends_on:
      - first
"""


def _write_minimal_root(root: Path, pipeline_id: str = "demo-pipe") -> None:
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(
        root / "categories.yaml",
        "categories:\n  demo:\n    description: d\n",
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
    _write(
        domain / "models.yaml",
        "models:\n  ok:\n    model: phi-4-q4-k-m-16384\n",
    )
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


def _member_summary(registry: PipelineRegistry, pipeline_id: str) -> dict[str, Any]:
    tree = build_tree(SimpleNamespace(pipeline_registry=registry))
    member = tree.members[pipeline_id]
    return dict(member.summary)


def _register(handler_class: type) -> None:
    HandlerRegistry.register_class(handler_class)


def _unregister(step_type: str) -> None:
    from systems.pipeline.core.domain_router import get_domain_router

    HandlerRegistry._generic_handler_classes.pop(step_type, None)
    get_domain_router()._generic_handler_classes.pop(step_type, None)


def test_undeclared_member_summary_keeps_legacy_keys_and_null_declarations(
    tmp_path: Path,
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    summary = _member_summary(_registry(root), "demo-pipe")
    canonical = capability_url("demo", "demo-pipe")
    assert summary["steps"] == 1
    assert summary["models"] == ["ok"]
    assert summary["domain"] == "demo"
    assert summary["version"] == "1.0"
    assert summary["timeout_seconds"] == 60
    assert summary["category"] == "demo"
    assert summary["url"] == canonical
    assert summary["paths"] is None
    _summary_must_not_expose_removed_n1_key(summary)
    assert summary["mutates"] is None
    assert summary["end_states"] is None
    assert summary["next"] is None
    assert summary["depends_on_surfaces"] is None
    assert summary["authority"] == canonical
    assert summary["declaration_sha256"] is None
    assert summary["links"] == {
        "validate": {"href": capability_url("demo", "demo-pipe", "validate")}
    }


def test_declared_fixture_handler_serves_schema_mutates_and_stable_hash(
    tmp_path: Path,
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_DescribeFixtureHandler)
        registry = _registry(root)
        summary = _member_summary(registry, "declared-pipe")
        assert summary["mutates"] == "read"
        validate_href = capability_url("demo", "declared-pipe", "validate")
        assert summary["paths"] is not None
        assert set(summary["paths"]) == {validate_href}
        post = summary["paths"][validate_href]["post"]
        assert post["operationId"] == "declared-pipe_validate"
        expected_schema = _FixtureArgs.model_json_schema()
        assert (
            post["requestBody"]["content"]["application/json"]["schema"]
            == expected_schema
        )
        assert summary["paths"] == _literal_paths_for_member("declared-pipe")
        assert expected_schema["properties"]["limit"]["default"] == 3
        _summary_must_not_expose_removed_n1_key(summary)
        assert summary["end_states"] is None
        assert summary["next"] is None
        assert summary["depends_on_surfaces"] is None
        assert summary["authority"] == capability_url("demo", "declared-pipe")
        first_hash = summary["declaration_sha256"]
        assert isinstance(first_hash, str) and len(first_hash) == 64

        second_hash = declaration_sha256(_DescribeFixtureHandler)
        assert summary["declaration_sha256"] == second_hash

        registry.reload_pipelines()
        again = _member_summary(registry, "declared-pipe")
        assert again["declaration_sha256"] == first_hash
    finally:
        _unregister(_FIXTURE_STEP)


def test_invalid_declaration_is_catalog_skipped_at_load(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "bad.yaml",
        _declared_yaml("bad-pipe", "l1_bad_mutates_fixture_v1"),
    )
    try:
        _register(_BadMutatesHandler)
        registry = _registry(root)
        assert "bad-pipe" not in registry.pipelines
        skip = next(
            row for row in registry.catalog_skips if row["pipeline_id"] == "bad-pipe"
        )
        assert skip["reason"] == "invalid_handler_declaration"
        assert skip["detail"] == "mutates_invalid"
    finally:
        _unregister("l1_bad_mutates_fixture_v1")


def test_invalid_args_model_schema_is_catalog_skipped_and_tree_still_builds(
    tmp_path: Path,
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "bad.yaml",
        _declared_yaml("bad-schema-pipe", "l1_bad_schema_fixture_v1"),
    )
    _write(
        domain / "good.yaml",
        _declared_yaml("good-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_BadSchemaHandler)
        _register(_DescribeFixtureHandler)
        registry = _registry(root)
        assert "bad-schema-pipe" not in registry.pipelines
        skip = next(
            row
            for row in registry.catalog_skips
            if row["pipeline_id"] == "bad-schema-pipe"
        )
        assert skip["reason"] == "invalid_handler_declaration"
        assert skip["detail"] == "args_model_schema_invalid"
        tree = build_tree(SimpleNamespace(pipeline_registry=registry))
        assert "good-pipe" in tree.members
        assert "bad-schema-pipe" not in tree.members
    finally:
        _unregister("l1_bad_schema_fixture_v1")
        _unregister(_FIXTURE_STEP)


@pytest.mark.parametrize(
    ("handler", "step_type", "pipeline_id"),
    [
        (_ListRootArgsHandler, "l1_list_root_args_fixture_v1", "list-root-pipe"),
        (_ScalarRootArgsHandler, "l1_scalar_root_args_fixture_v1", "scalar-root-pipe"),
    ],
)
def test_non_object_args_model_schema_is_catalog_skipped_at_load(
    tmp_path: Path,
    handler: type,
    step_type: str,
    pipeline_id: str,
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "bad.yaml",
        _declared_yaml(pipeline_id, step_type),
    )
    try:
        _register(handler)
        registry = _registry(root)
        assert pipeline_id not in registry.pipelines
        skip = next(
            row for row in registry.catalog_skips if row["pipeline_id"] == pipeline_id
        )
        assert skip["reason"] == "invalid_handler_declaration"
        assert skip["detail"] == "args_model_schema_not_object"
    finally:
        _unregister(step_type)


def test_nested_args_model_still_loads(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "nested.yaml",
        _declared_yaml("nested-pipe", "l1_nested_args_fixture_v1"),
    )
    try:
        _register(_NestedArgsHandler)
        registry = _registry(root)
        assert "nested-pipe" in registry.pipelines
        summary = _member_summary(registry, "nested-pipe")
        validate_href = capability_url("demo", "nested-pipe", "validate")
        schema = summary["paths"][validate_href]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        assert schema["type"] == "object"
        assert schema == _NestedArgs.model_json_schema()
    finally:
        _unregister("l1_nested_args_fixture_v1")


def test_recursive_args_model_still_loads(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "recursive.yaml",
        _declared_yaml("recursive-pipe", "l1_recursive_args_fixture_v1"),
    )
    try:
        model_schema = _RecursiveArgs.model_json_schema()
        assert "$ref" in model_schema
        _register(_RecursiveArgsHandler)
        registry = _registry(root)
        assert "recursive-pipe" in registry.pipelines
        summary = _member_summary(registry, "recursive-pipe")
        validate_href = capability_url("demo", "recursive-pipe", "validate")
        schema = summary["paths"][validate_href]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        assert schema == model_schema
    finally:
        _unregister("l1_recursive_args_fixture_v1")


def test_root_model_over_base_model_still_loads(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "root-base.yaml",
        _declared_yaml("root-base-pipe", "l1_root_over_base_args_fixture_v1"),
    )
    try:
        model_schema = _RootOverBaseArgs.model_json_schema()
        assert "$ref" in model_schema
        _register(_RootOverBaseArgsHandler)
        registry = _registry(root)
        assert "root-base-pipe" in registry.pipelines
        summary = _member_summary(registry, "root-base-pipe")
        validate_href = capability_url("demo", "root-base-pipe", "validate")
        schema = summary["paths"][validate_href]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        assert schema == model_schema
    finally:
        _unregister("l1_root_over_base_args_fixture_v1")


def test_list_root_over_recursive_args_model_is_catalog_skipped_at_load(
    tmp_path: Path,
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "bad.yaml",
        _declared_yaml(
            "list-recursive-root-pipe", "l1_list_recursive_root_args_fixture_v1"
        ),
    )
    try:
        list_recursive_schema = _ListRecursiveRootArgs.model_json_schema()
        assert list_recursive_schema.get("type") == "array"
        _register(_ListRecursiveRootArgsHandler)
        registry = _registry(root)
        assert "list-recursive-root-pipe" not in registry.pipelines
        skip = next(
            row
            for row in registry.catalog_skips
            if row["pipeline_id"] == "list-recursive-root-pipe"
        )
        assert skip["reason"] == "invalid_handler_declaration"
        assert skip["detail"] == "args_model_schema_not_object"
    finally:
        _unregister("l1_list_recursive_root_args_fixture_v1")


def test_two_step_declared_handler_gets_null_declaration_fields(
    tmp_path: Path,
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "two-step.yaml",
        _two_step_declared_yaml("two-step-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_DescribeFixtureHandler)
        summary = _member_summary(_registry(root), "two-step-pipe")
        assert summary["declaration_sha256"] is None
        assert summary["mutates"] is None
        assert summary["paths"] is None
        _summary_must_not_expose_removed_n1_key(summary)
    finally:
        _unregister(_FIXTURE_STEP)


def test_declared_without_args_model_has_paths_none(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "mutates-only.yaml",
        _declared_yaml("mutates-only-pipe", "l1_mutates_only_fixture_v1"),
    )
    try:
        _register(_MutatesOnlyHandler)
        summary = _member_summary(_registry(root), "mutates-only-pipe")
        assert summary["mutates"] == "read"
        assert summary["paths"] is None
        assert summary["declaration_sha256"] is not None
        _summary_must_not_expose_removed_n1_key(summary)
    finally:
        _unregister("l1_mutates_only_fixture_v1")


def test_no_member_summary_contains_removed_n1_wire_key(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_DescribeFixtureHandler)
        tree = build_tree(SimpleNamespace(pipeline_registry=_registry(root)))
        for member in tree.members.values():
            _summary_must_not_expose_removed_n1_key(dict(member.summary))
    finally:
        _unregister(_FIXTURE_STEP)


def test_declaration_sha256_uses_args_model_schema_payload_key(
    tmp_path: Path,
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_DescribeFixtureHandler)
        summary = _member_summary(_registry(root), "declared-pipe")
        payload = {
            "args_model_schema": _FIXTURE_ARGS_SCHEMA_LITERAL,
            "mutates": "read",
            "end_states": None,
            "next": None,
            "depends_on_surfaces": None,
        }
        expected_sha = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        assert summary["declaration_sha256"] == expected_sha
        wrong_key_payload = {
            "args_schema": _FIXTURE_ARGS_SCHEMA_LITERAL,
            "mutates": "read",
            "end_states": None,
            "next": None,
            "depends_on_surfaces": None,
        }
        wrong_key_sha = hashlib.sha256(
            json.dumps(wrong_key_payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        assert summary["declaration_sha256"] != wrong_key_sha
    finally:
        _unregister(_FIXTURE_STEP)


def test_paths_null_when_member_validate_href_fails_tree_still_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    _write(
        root / "demo" / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_DescribeFixtureHandler)
        registry = _registry(root)
        import systems.pipeline.registry.handler_declarations as decl_mod

        def _href_boom(_category: str, _member_id: str) -> str:
            raise RuntimeError("member_validate_href failed")

        monkeypatch.setattr(decl_mod, "member_validate_href", _href_boom)
        tree = build_tree(SimpleNamespace(pipeline_registry=registry))
        assert set(tree.members) == {"demo-pipe", "declared-pipe"}
        summary = dict(tree.members["declared-pipe"].summary)
        assert summary["paths"] is None
        assert summary["mutates"] == "read"
        expected_sha = declaration_sha256(_DescribeFixtureHandler)
        assert summary["declaration_sha256"] == expected_sha
    finally:
        _unregister(_FIXTURE_STEP)


def test_declaration_sha256_identical_under_different_link_bases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pipelines"
    domain = root / "demo"
    domain.mkdir(parents=True)
    _write(root / "categories.yaml", "categories:\n  demo:\n    description: d\n")
    _write(
        domain / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    try:
        _register(_DescribeFixtureHandler)
        registry = _registry(root)
        monkeypatch.setattr(
            capability_urls,
            "CAPABILITIES_API_PREFIX",
            "/api/v1/capabilities",
        )
        first = _member_summary(registry, "declared-pipe")
        first_paths_key = next(iter(first["paths"]))
        first_hash = first["declaration_sha256"]

        monkeypatch.setattr(
            capability_urls,
            "CAPABILITIES_API_PREFIX",
            "/alt-root/capabilities",
        )
        second = _member_summary(registry, "declared-pipe")
        second_paths_key = next(iter(second["paths"]))
        assert second["declaration_sha256"] == first_hash
        assert second_paths_key != first_paths_key
        assert second_paths_key.startswith("/alt-root/capabilities")
    finally:
        _unregister(_FIXTURE_STEP)


def test_member_get_preserves_legacy_key_values(tmp_path: Path) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    domain = root / "demo"
    _write(
        domain / "declared.yaml",
        _declared_yaml("declared-pipe", _FIXTURE_STEP),
    )
    undeclared_url = capability_url("demo", "demo-pipe")
    declared_url = capability_url("demo", "declared-pipe")

    try:
        _register(_DescribeFixtureHandler)
        registry = _registry(root)

        app = FastAPI()
        app.include_router(capability_routes.router, prefix="/api/v1")
        app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
            pipeline_registry=registry,
            is_pipeline_system_ready=True,
        )
        app.dependency_overrides[get_auth_dependency] = lambda: {}
        client = TestClient(app)

        undeclared = client.get("/api/v1/capabilities/demo/demo-pipe")
        assert undeclared.status_code == 200, undeclared.text
        body = undeclared.json()
        assert body["steps"] == 1
        assert body["models"] == ["ok"]
        assert body["domain"] == "demo"
        assert body["version"] == "1.0"
        assert body["timeout_seconds"] == 60
        assert body["category"] == "demo"
        assert body["url"] == undeclared_url
        assert body["paths"] is None
        _summary_must_not_expose_removed_n1_key(body)
        assert body["mutates"] is None
        assert body["end_states"] is None
        assert body["next"] is None
        assert body["depends_on_surfaces"] is None
        assert body["authority"] == undeclared_url
        assert body["declaration_sha256"] is None
        assert body["links"]["validate"]["href"] == capability_url(
            "demo", "demo-pipe", "validate"
        )

        declared = client.get("/api/v1/capabilities/demo/declared-pipe")
        assert declared.status_code == 200, declared.text
        declared_body = declared.json()
        assert declared_body["mutates"] == "read"
        validate_href = capability_url("demo", "declared-pipe", "validate")
        assert set(declared_body["paths"]) == {validate_href}
        schema = declared_body["paths"][validate_href]["post"]["requestBody"][
            "content"
        ]["application/json"]["schema"]
        assert schema == _FixtureArgs.model_json_schema()
        assert declared_body["paths"] == _literal_paths_for_member("declared-pipe")
        _summary_must_not_expose_removed_n1_key(declared_body)
        assert declared_body["end_states"] is None
        assert declared_body["next"] is None
        assert declared_body["depends_on_surfaces"] is None
        assert declared_body["authority"] == declared_url
        assert isinstance(declared_body["declaration_sha256"], str)
        assert len(declared_body["declaration_sha256"]) == 64
        assert declared_body["links"]["validate"]["href"] == capability_url(
            "demo", "declared-pipe", "validate"
        )
    finally:
        _unregister(_FIXTURE_STEP)
