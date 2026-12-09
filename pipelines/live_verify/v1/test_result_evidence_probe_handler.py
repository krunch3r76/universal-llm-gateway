"""Unit tests for result-evidence-probe handler (I6.2)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from systems.pipeline.core.handlers.registry import HandlerRegistry
from systems.pipeline.core.schemas import PipelineSpec, StepConfig
from systems.pipeline.registry.core import PipelineRegistry
from systems.pipeline.registry.handler_declarations import (
    declaration_sha256,
    invalid_handler_declaration_reason,
    resolve_step_handler_class,
)
from systems.pipeline.user_handlers import load_user_handlers

from pipelines.live_verify.v1.handlers import result_evidence_probe as probe_mod
from pipelines.live_verify.v1.handlers.result_evidence_probe import (
    ResultEvidenceProbeHandler,
    ResultEvidenceProbeResult,
)

pytestmark = pytest.mark.offline

REPO = Path(__file__).resolve().parents[3]


def test_probe_handler_declares_read_and_result_model() -> None:
    assert ResultEvidenceProbeHandler.mutates == "read"
    assert ResultEvidenceProbeHandler.result_model is ResultEvidenceProbeResult
    assert invalid_handler_declaration_reason(ResultEvidenceProbeHandler) is None


def test_result_evidence_probe_loads_in_registry() -> None:
    HandlerRegistry._ensure_initialized()
    load_user_handlers(REPO / "pipelines")
    reg = PipelineRegistry(
        search_paths=[str(REPO / "pipelines")],
        config_base_dir=REPO,
    )
    reg.load()
    assert "result-evidence-probe" in reg.pipelines
    spec = reg.pipelines["result-evidence-probe"]
    handler = resolve_step_handler_class(spec)
    assert handler is not None
    assert handler.__name__ == "ResultEvidenceProbeHandler"
    assert handler.mutates == "read"
    assert declaration_sha256(handler)


@pytest.mark.asyncio
async def test_probe_registered_member_observed_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_id = "live-verify"
    sha = "abc" * 21 + "a"
    spec = PipelineSpec(
        id=target_id,
        version="1",
        type="live_verify",
        category="live_verify",
        steps=[StepConfig(id="only", type="live_verify_verdict_v1")],
        output="only",
    )
    registry = SimpleNamespace(
        pipelines={target_id: spec},
    )

    def _resolve(_spec: PipelineSpec) -> tuple[str | None, object | None]:
        if _spec.id == target_id:
            return sha, None
        return None, None

    monkeypatch.setattr(probe_mod, "resolve_member_declaration", _resolve)

    handler = ResultEvidenceProbeHandler()
    context = SimpleNamespace(options={"member": target_id}, _registry=registry)
    out = await handler.execute(SimpleNamespace(), context)
    assert out.json is not None
    body = ResultEvidenceProbeResult.model_validate(out.json)
    assert body.evidence.requested == {"member": target_id}
    reg_fact = body.evidence.observed["registered"]
    assert reg_fact.state == "observed"
    assert reg_fact.value is True
    sha_fact = body.evidence.observed["declaration_sha256"]
    assert sha_fact.state == "observed"
    assert sha_fact.value == sha
    assert reg_fact.source == "stargate:pipeline_registry"
    assert sha_fact.source == "stargate:pipeline_registry"


@pytest.mark.asyncio
async def test_probe_missing_member_unknown_declaration_sha256() -> None:
    registry = SimpleNamespace(pipelines={})
    handler = ResultEvidenceProbeHandler()
    context = SimpleNamespace(
        options={"member": "no-such-pipeline"},
        _registry=registry,
    )
    out = await handler.execute(SimpleNamespace(), context)
    assert out.json is not None
    body = ResultEvidenceProbeResult.model_validate(out.json)
    assert body.evidence.observed["registered"].state == "observed"
    assert body.evidence.observed["registered"].value is False
    unknown = body.evidence.observed["declaration_sha256"]
    assert unknown.state == "unknown"
    assert unknown.reason == "member_not_registered"
