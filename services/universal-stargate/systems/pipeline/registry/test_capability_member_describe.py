"""L1 describe fields on capability member summaries."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from capability_tree.capability_urls import capability_url
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.capability_source import build_tree
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import declaration_sha256
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import capabilities as capability_routes

pytestmark = pytest.mark.offline

_FIXTURE_STEP = "l1_describe_fixture_v1"


class _FixtureArgs(BaseModel):
    limit: int = Field(default=3, ge=1)


class _DescribeFixtureHandler:
    step_type = _FIXTURE_STEP
    args_model = _FixtureArgs
    mutates = "read"


class _BadMutatesHandler:
    step_type = "l1_bad_mutates_fixture_v1"
    mutates = "invalid-value"  # type: ignore[assignment]


class _BadSchemaArgs(BaseModel):
    f: Callable[[], int] = lambda: 1  # type: ignore[assignment]


class _BadSchemaHandler:
    step_type = "l1_bad_schema_fixture_v1"
    args_model = _BadSchemaArgs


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
    assert summary["args_schema"] is None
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
        assert isinstance(summary["args_schema"], dict)
        assert summary["args_schema"]["properties"]["limit"]["default"] == 3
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
        assert summary["args_schema"] is None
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
        assert body["args_schema"] is None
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
        assert declared_body["args_schema"] == {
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
