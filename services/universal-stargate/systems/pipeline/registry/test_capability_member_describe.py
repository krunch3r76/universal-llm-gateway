"""L1 describe fields on capability member summaries."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from capability_tree.capability_urls import capability_url
from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.registry.capability_source import build_tree
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import declaration_sha256
from systems.proxy.dependencies import get_auth_dependency, get_proxy
from systems.proxy.routers.api import capabilities as capability_routes

pytestmark = pytest.mark.offline

_FIXTURE_STEP = "l1_describe_fixture_v1"
_LEGACY_SUMMARY_KEYS: tuple[str, ...] = (
    "steps",
    "models",
    "domain",
    "version",
    "timeout_seconds",
    "category",
    "url",
)


class _FixtureArgs(BaseModel):
    limit: int = Field(default=3, ge=1)


class _DescribeFixtureHandler:
    step_type = _FIXTURE_STEP
    args_model = _FixtureArgs
    mutates = "read"


class _BadMutatesHandler:
    step_type = "l1_bad_mutates_fixture_v1"
    mutates = "invalid-value"  # type: ignore[assignment]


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


def test_member_get_preserves_legacy_key_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "pipelines"
    _write_minimal_root(root)
    registry = _registry(root)
    expected_legacy = {
        key: _member_summary(registry, "demo-pipe")[key] for key in _LEGACY_SUMMARY_KEYS
    }

    app = FastAPI()
    app.include_router(capability_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_proxy] = lambda: SimpleNamespace(
        pipeline_registry=registry,
        is_pipeline_system_ready=True,
    )
    app.dependency_overrides[get_auth_dependency] = lambda: {}
    client = TestClient(app)
    response = client.get("/api/v1/capabilities/demo/demo-pipe")
    assert response.status_code == 200, response.text
    body = response.json()
    for key in _LEGACY_SUMMARY_KEYS:
        assert body[key] == expected_legacy[key]