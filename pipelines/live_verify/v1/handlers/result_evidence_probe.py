"""Result-evidence proof member — read the live pipeline registry (decision 7)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, override

from admission_common.result_evidence import ResultEvidenceResult
from pydantic import BaseModel, Field, ValidationError
from systems.pipeline.core.handlers.builtin import BaseHandler
from systems.pipeline.core.handlers.protocol import StepOutput
from systems.pipeline.registry.handler_declarations import resolve_member_declaration

_SOURCE = "stargate:pipeline_registry"


class ResultEvidenceProbeArgs(BaseModel):
    """Pipeline options for the probe: the member pipeline id to look up in the registry."""

    member: str = Field(min_length=1)


class ResultEvidenceProbeResult(ResultEvidenceResult):
    """Structured result for ``result-evidence-probe``; evidence only."""


class ResultEvidenceProbeHandler(BaseHandler):
    """Report whether a pipeline member is registered and its declaration hash."""

    step_type = "result_evidence_probe_v1"
    args_model = ResultEvidenceProbeArgs
    mutates = "read"
    result_model = ResultEvidenceProbeResult

    @override
    async def execute(self, step: Any, context: Any) -> StepOutput:
        del step
        opts = getattr(context, "options", {}) or {}
        try:
            args = ResultEvidenceProbeArgs.model_validate(opts)
        except ValidationError as exc:
            err = {"ok": False, "error": "invalid_options", "details": exc.errors()}
            return StepOutput(raw=json.dumps(err), json=err, error="invalid_options")

        member_id = args.member
        as_of = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        registry = getattr(context, "_registry", None)
        pipelines = getattr(registry, "pipelines", None) if registry is not None else None
        registered = bool(
            isinstance(pipelines, dict) and member_id in pipelines
        )

        observed: dict[str, Any] = {
            "registered": {
                "state": "observed",
                "value": registered,
                "source": _SOURCE,
                "as_of": as_of,
            }
        }
        if registered and registry is not None and isinstance(pipelines, dict):
            spec = pipelines[member_id]
            sha, _args_model = resolve_member_declaration(spec)
            if sha is not None:
                observed["declaration_sha256"] = {
                    "state": "observed",
                    "value": sha,
                    "source": _SOURCE,
                    "as_of": as_of,
                }
            else:
                observed["declaration_sha256"] = {
                    "state": "unknown",
                    "reason": "declaration_unavailable",
                    "source": _SOURCE,
                    "as_of": as_of,
                }
        else:
            observed["declaration_sha256"] = {
                "state": "unknown",
                "reason": "member_not_registered",
                "source": _SOURCE,
                "as_of": as_of,
            }

        payload = {
            "evidence": {
                "requested": {"member": member_id},
                "observed": observed,
            }
        }
        return StepOutput(raw=json.dumps(payload), json=payload)
