"""In-container execution of chat_session reads for the io Claude house.

The MCP tool stays a relay. This module is the local target of that relay
when the caller names loopback port 9343 and the process is on the docker
bridge. The dial itself is rewritten to the gateway forwarder by ReadonlyCDP.
"""

from __future__ import annotations

import asyncio
from typing import Any


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def run_probe(body: dict[str, Any]) -> dict[str, Any]:
    from cdp_ask.chat_session_harvest import execute_probe
    from cdp_ask.chat_session_models import ChatHarvestRequest

    result = _run(execute_probe(ChatHarvestRequest.model_validate(body)))
    return result.model_dump(exclude_none=True)


def run_preflight(body: dict[str, Any]) -> dict[str, Any]:
    from cdp_ask.code_project_submit import (
        CodeProjectPreflightRequest,
        execute_preflight,
    )

    return _run(execute_preflight(CodeProjectPreflightRequest.model_validate(body)))


def run_submit(body: dict[str, Any]) -> dict[str, Any]:
    from cdp_ask.code_project_submit import CodeProjectSubmitRequest, execute_submit

    return _run(execute_submit(CodeProjectSubmitRequest.model_validate(body)))


def run_observe(body: dict[str, Any]) -> dict[str, Any]:
    from cdp_ask.chat_session_observe import execute_observe
    from chat_harvest.dom_observation_request import ChatObserveRequest

    payload = dict(body)
    url = str(payload.get("url") or "")
    if "code/project/" not in url and not payload.get("match_terms"):
        return {
            "outcome": "refused",
            "code": "invalid_pattern",
            "reason": "match_terms are required except for a code project read",
            "opened_on_demand": False,
        }
    if not payload.get("match_terms"):
        payload["match_terms"] = ["io"]
    result, refuse = _run(execute_observe(ChatObserveRequest.model_validate(payload)))
    if refuse is not None:
        return refuse
    return result or {"outcome": "refused", "code": "empty", "opened_on_demand": False}
