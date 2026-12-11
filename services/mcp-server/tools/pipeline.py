"""Pipeline tool — unified ``pipeline(op, …)`` primary MCP surface.

Single primary tool dispatching by
``op ∈ {run, async, result, validate, stats, cancel, list, read}``
to per-op private handlers. Enables agents to run pipelines synchronously,
dispatch async jobs, fetch results, and validate configs — all through
one first-class schema.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, unquote

import httpx
from mcp_events import monotonic_now, record
from mcp_toolprogress import toolprogress_begin, toolprogress_end, toolprogress_phase
from transport_utils import make_sync_client
from universal_logging import get_logger

from ._restart_probe import annotate_unreachable_error

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = get_logger(__name__)


def _stargate_headers() -> dict[str, str]:
    """Copy the bound request surface onto Stargate calls.

    Absent metadata sends no surface header. The jobs satellite then refuses
    the call; this helper does not invent a surface.
    """
    from request_profile import current_request_metadata

    surface = (current_request_metadata() or {}).get("surface")
    if isinstance(surface, str) and surface:
        return {"X-ULG-Surface": surface}
    return {}


STARGATE_URL = os.environ.get("STARGATE_URL", "http://io:9999")
_RUN_TIMEOUT_FALLBACK = 480.0
_TIMEOUT_BUFFER = 30.0
_VALIDATE_TIMEOUT = 15.0
_DISPATCH_TIMEOUT = 15.0
_RESULT_MAX_WAIT = 60.0
_RESULT_POLL_BUFFER = 15.0
_CAPABILITY_PREFIX = "/api/v1/capabilities/"
_PATH_SPLIT = re.compile(r"[/\\]")

_QUERY_SOCKET = os.environ.get(
    "EVENTS_QUERY_SOCK", "/tmp/universal-protocol/events-query.sock"
)

_pipeline_timeouts: dict[str, float] = {}
_last_timeout_refresh_monotonic = 0.0
_TIMEOUT_CACHE_TTL_S = 60.0


def _fetch_pipelines_metadata() -> dict[str, Any]:
    """Fetch pipeline registry metadata from Stargate.

    Returns:
        Decoded JSON payload from ``/api/v1/capabilities``.
    """
    url = "/api/v1/capabilities"
    try:
        with make_sync_client(STARGATE_URL, timeout=_VALIDATE_TIMEOUT) as client:
            resp = client.get(url, headers=_stargate_headers())
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError:
        logger.warning(
            "Failed to fetch pipelines metadata from %s/%s",
            STARGATE_URL,
            url,
            exc_info=True,
        )
        raise


def _cache_pipeline_timeouts(pipelines: dict[str, Any]) -> None:
    """Refresh the local timeout cache from a pipelines metadata mapping."""
    _pipeline_timeouts.clear()
    for pid, info in pipelines.items():
        ts = info.get("timeout_seconds")
        if isinstance(ts, int | float) and ts > 0:
            _pipeline_timeouts[pid] = float(ts)


def _refresh_pipeline_timeouts() -> None:
    """Refresh cached pipeline timeouts from the live Stargate registry."""
    global _last_timeout_refresh_monotonic
    try:
        data = _fetch_pipelines_metadata()
    except Exception as exc:
        logger.warning(
            "Pipeline metadata fetch failed; using cached/fallback timeouts: %s",
            exc,
        )
        return

    pipelines = data.get("members", data.get("pipelines", {}))
    if not isinstance(pipelines, dict):
        logger.warning(
            "Pipeline metadata fetch returned unexpected payload shape: %r",
            type(pipelines).__name__,
        )
        return
    _cache_pipeline_timeouts(pipelines)
    _last_timeout_refresh_monotonic = monotonic_now()


def resolve_timeout(pipeline_id: str, explicit: float | None) -> float:
    """Determine effective HTTP timeout for a pipeline call."""
    if explicit is not None:
        return explicit

    cache_age = monotonic_now() - _last_timeout_refresh_monotonic
    if not _pipeline_timeouts or cache_age > _TIMEOUT_CACHE_TTL_S:
        _refresh_pipeline_timeouts()

    configured = _pipeline_timeouts.get(pipeline_id)
    if configured is not None:
        return configured + _TIMEOUT_BUFFER

    return _RUN_TIMEOUT_FALLBACK


def _query_event_service(body: dict[str, Any]) -> dict[str, Any]:
    """Call the origin observability resource described by a legacy body."""
    from event_store.query_client import list_members, query_member, query_sql

    url = f"unix://{_QUERY_SOCKET}"
    try:
        kind = body.get("type")
        if kind == "sql":
            return query_sql(
                str(body.get("sql") or ""),
                params=body.get("params") or None,
                limit=int(body.get("limit", 100)),
                url=url,
            )
        if kind == "operations":
            return list_members(url=url)
        return query_member(
            str(body.get("name") or ""),
            body.get("params") or {},
            url=url,
        )
    except Exception as exc:
        logger.warning("Event service query failed: %s", exc)
        return {"error": f"Event service query failed: {exc}"}


def _pipeline_metadata_from_response(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return Stargate ``pipeline`` block when present (e.g. ``retrieval`` metadata)."""
    pipeline = data.get("pipeline")
    return pipeline if isinstance(pipeline, dict) and pipeline else None


def _validate_error(pipeline_id: str, message: str) -> dict[str, Any]:
    """Build a consistent error shape for validate-op failures."""
    return {
        "valid": False,
        "pipeline": pipeline_id,
        "errors": [message],
        "steps": 0,
        "models": [],
        "domain": "",
    }


def _pipeline_run(
    pipeline_id: str,
    messages: list[dict[str, str]],
    options: dict[str, Any] | None,
    timeout: float | None,
) -> dict[str, Any]:
    t0 = monotonic_now()
    record("mcp.pipeline.run.called", pipeline=pipeline_id)
    tp_t0, tp_timer = toolprogress_begin("pipeline", pipeline=pipeline_id)

    effective_timeout = resolve_timeout(pipeline_id, timeout)
    body: dict[str, Any] = {"model": pipeline_id, "messages": messages}
    if options:
        body["pipeline_options"] = options

    tp_err: str | None = None
    tp_exec_id: str | None = None
    try:
        toolprogress_phase("pipeline", "stargate_post_begin", pipeline=pipeline_id)
        url = "/v1/chat/completions"
        with make_sync_client(STARGATE_URL, timeout=effective_timeout) as client:
            resp = client.post(url, json=body, headers=_stargate_headers())
            resp.raise_for_status()
            data = resp.json()
        toolprogress_phase("pipeline", "stargate_post_done", pipeline=pipeline_id)

        duration = monotonic_now() - t0
        content = ""
        choices = data.get("choices", [])
        if choices:
            content = choices[0].get("message", {}).get("content", "")

        tp_exec_id = resp.headers.get("x-pipeline-execution-id", "") or None

        result: dict[str, Any] = {
            "content": content,
            "model": data.get("model", pipeline_id),
            "duration_s": round(duration, 3),
        }
        if tp_exec_id:
            result["execution_id"] = tp_exec_id
        if "usage" in data:
            result["usage"] = data["usage"]
        pipeline_meta = _pipeline_metadata_from_response(data)
        if pipeline_meta is not None:
            result["pipeline"] = pipeline_meta

        record(
            "mcp.pipeline.run.completed",
            pipeline=pipeline_id,
            duration_s=round(duration, 3),
            content_length=len(content),
        )
        return result
    except httpx.TimeoutException:
        duration = monotonic_now() - t0
        tp_err = "timeout"
        record(
            "mcp.pipeline.run.failed",
            pipeline=pipeline_id,
            error="timeout",
            duration_s=round(duration, 3),
        )
        return {
            "error": f"Pipeline '{pipeline_id}' timed out after {effective_timeout}s."
        }
    except httpx.ConnectError as e:
        tp_err = "connect_error"
        record("mcp.pipeline.run.failed", pipeline=pipeline_id, error="connect_error")
        return annotate_unreachable_error(
            code="stargate_unreachable",
            message=f"Stargate not reachable: {e}",
            service="stargate",
            flat_error=True,
        )
    except httpx.HTTPStatusError as e:
        tp_err = f"http_{e.response.status_code}"
        record(
            "mcp.pipeline.run.failed",
            pipeline=pipeline_id,
            error=f"{e.response.status_code}",
        )
        result = {
            "error": f"Pipeline error: {e.response.status_code} {e.response.reason_phrase}"
        }
        try:
            detail = e.response.text.strip()
        except Exception as exc:
            logger.warning("Failed reading pipeline error response body: %s", exc)
        else:
            if detail:
                result["detail"] = detail[:500]
        return result
    except Exception as exc:
        tp_err = str(exc)
        raise
    finally:
        toolprogress_end(
            tp_t0,
            tp_timer,
            "pipeline",
            error=tp_err,
            pipeline=pipeline_id,
            execution_id=tp_exec_id,
        )


def _pipeline_async(
    pipeline_id: str,
    messages: list[dict[str, str]],
    options: dict[str, Any] | None,
    result_delivery: dict[str, Any] | None,
    caller_agent: str | None,
) -> dict[str, Any]:
    t0 = monotonic_now()
    record("mcp.pipeline.async.called", pipeline=pipeline_id)

    body: dict[str, Any] = {"model": pipeline_id, "messages": messages}
    if options:
        body["pipeline_options"] = options
    if result_delivery:
        body["result_delivery"] = result_delivery
    if caller_agent:
        body["caller_agent"] = caller_agent

    try:
        with make_sync_client(STARGATE_URL, timeout=_DISPATCH_TIMEOUT) as client:
            listed = client.get(
                "/api/v1/capabilities",
                params={"id": pipeline_id},
                headers=_stargate_headers(),
            )
            if listed.status_code >= 400:
                try:
                    return listed.json()
                except ValueError:
                    return {
                        "error": {
                            "code": f"http_{listed.status_code}",
                            "message": listed.text[:500],
                        }
                    }
            url = listed.json()["url"]
            resp = client.post(url, json=body, headers=_stargate_headers())
        if resp.status_code >= 400:
            try:
                payload = resp.json()
            except ValueError:
                payload = {
                    "error": {
                        "code": f"http_{resp.status_code}",
                        "message": resp.text[:500],
                    }
                }
            record(
                "mcp.pipeline.async.failed",
                pipeline=pipeline_id,
                status_code=resp.status_code,
            )
            return payload if isinstance(payload, dict) else {"error": payload}

        data = resp.json()
        record(
            "mcp.pipeline.async.dispatched",
            pipeline=pipeline_id,
            execution_id=data.get("execution_id", ""),
            duration_s=round(monotonic_now() - t0, 3),
        )
        return data
    except httpx.ConnectError as exc:
        record("mcp.pipeline.async.failed", pipeline=pipeline_id, error="connect_error")
        return annotate_unreachable_error(
            code="stargate_unreachable",
            message=f"Stargate not reachable: {exc}",
            service="stargate",
        )
    except httpx.HTTPError as exc:
        record("mcp.pipeline.async.failed", pipeline=pipeline_id, error=str(exc))
        return {"error": {"code": "http_error", "message": str(exc)}}


def _path_has_dotdot(value: str) -> bool:
    """True when any slash or backslash segment is ``..`` or ``%2e%2e``."""
    candidates = (value, unquote(value), unquote(unquote(value)))
    for candidate in candidates:
        for segment in _PATH_SPLIT.split(candidate):
            if segment == ".." or segment.lower() == "%2e%2e":
                return True
    return False


_CAPABILITY_VOCAB_PREFIX = "capability:"
# config/capabilities.yaml satellite categories. A slash id outside this set
# is a local pipeline (writing/writer-specialist-v1), not a satellite relay.
_SATELLITE_CATEGORY_FALLBACK = frozenset({"observability", "jobs", "web_fetcher"})
_satellite_category_names: frozenset[str] | None = None


def _load_satellite_category_names() -> frozenset[str]:
    """Return satellite category names from config/capabilities.yaml.

    A missing or unreadable file falls back to the three checked-in
    satellite categories so a local pipeline slash id is not posted as a
    relay body that Stargate then rejects for a missing ``model``.
    """
    global _satellite_category_names
    if _satellite_category_names is not None:
        return _satellite_category_names
    path = Path(__file__).resolve().parents[3] / "config" / "capabilities.yaml"
    try:
        import yaml
    except ImportError:
        _satellite_category_names = _SATELLITE_CATEGORY_FALLBACK
        return _satellite_category_names
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        _satellite_category_names = _SATELLITE_CATEGORY_FALLBACK
        return _satellite_category_names
    categories = raw.get("categories") if isinstance(raw, dict) else None
    names = {
        name
        for name, spec in (categories or {}).items()
        if isinstance(spec, dict) and spec.get("implementation") == "satellite"
    }
    _satellite_category_names = frozenset(names) or _SATELLITE_CATEGORY_FALLBACK
    return _satellite_category_names


def _is_satellite_category(category: str) -> bool:
    """True when *category* is a satellite relay, not a local pipeline category."""
    return category in _load_satellite_category_names()


def _resolve_pipeline_id(
    pipeline_id: str | None,
    pipeline: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Accept ``pipeline`` as an alias of ``pipeline_id``.

    Callers that send ``pipeline=writing/writer-specialist-v1`` used to miss
    the required slot and 422. Differing values in both names are rejected
    rather than silently picking one.
    """
    primary = pipeline_id.strip() if isinstance(pipeline_id, str) else ""
    alias = pipeline.strip() if isinstance(pipeline, str) else ""
    if primary and alias and primary != alias:
        return None, {
            "error": {
                "code": "conflicting_pipeline_id",
                "message": (
                    "pipeline_id and pipeline name the same slot; "
                    "pass one, or the same value in both"
                ),
            }
        }
    return (primary or alias or None), None


def _strip_capability_vocab_prefix(pipeline_id: str | None) -> str | None:
    """Drop one leading ``capability:`` jobs-vocabulary prefix when present."""
    if not pipeline_id:
        return pipeline_id
    if pipeline_id.startswith(_CAPABILITY_VOCAB_PREFIX):
        return pipeline_id[len(_CAPABILITY_VOCAB_PREFIX) :]
    return pipeline_id


def _capability_id_shape_error(pipeline_id: str) -> dict[str, Any] | None:
    """Reject anything other than exactly ``<category>/<member>`` with no ``..``."""
    category, separator, member = pipeline_id.partition("/")
    if (
        separator != "/"
        or "/" in member
        or not category
        or not member
        or _path_has_dotdot(pipeline_id)
    ):
        return {
            "error": {
                "code": "capability_id_invalid",
                "message": (
                    "capability id must be exactly <category>/<member> "
                    "with both halves non-empty and no '..' segment"
                ),
            }
        }
    return None


def _capability_async(
    member_path: str,
    options: dict[str, Any] | None,
    messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """POST a ``<category>/<member>`` run through the Stargate capability relay.

    Stargate swaps in the satellite token (capabilities.yaml ``auth_env``); this
    call carries only the bound surface. Error bodies pass through with
    ``status_code`` so an unknown category or member is not a local error.
    Local pipeline members take ``options.model`` (or flat options/messages).
    The bare id (e.g. ``writer-specialist-v1``) is an alias.
    A top-level ``dispatch_thread_id`` is forwarded on both paths; on the local path a flat one also stays in pipeline_options.
    """
    category, separator, member = member_path.partition("/")
    satellite = separator == "/" and _is_satellite_category(category)
    opts = options or {}
    flat = any(
        key
        not in {
            "args",
            "output_contract",
            "model",
            "pipeline_options",
            "dispatch_thread_id",
        }
        for key in opts
    )
    model = opts.get("model")
    if isinstance(model, str) and model.strip() in {member_path, f"{category}/{member}"}:
        model = member
    heuristic_local = (
        (isinstance(model, str) and bool(model.strip()))
        or isinstance(opts.get("pipeline_options"), dict)
        or (isinstance(messages, list) and len(messages) > 0)
        or flat
    )
    # Non-satellite slash ids (writing/writer-specialist-v1) are local
    # pipelines. Posting the satellite {args, output_contract} body 422s
    # because DispatchRequest requires model.
    local = heuristic_local or not satellite
    if local:
        member = member or member_path.split("/")[-1]
        args = opts.get("args") if isinstance(opts.get("args"), dict) else {}
        if isinstance(opts.get("pipeline_options"), dict):
            pipeline_options = {**args, **opts["pipeline_options"]}
        else:
            flat = {
                key: value
                for key, value in opts.items()
                if key
                not in {
                    "args",
                    "output_contract",
                    "model",
                    "pipeline_options",
                }
            }
            pipeline_options = {**args, **flat}
        body: dict[str, Any] = {
            "model": model or member,
            "messages": messages or [],
            "pipeline_options": pipeline_options,
            "output_contract": opts.get("output_contract", "inline"),
        }
    else:
        body = {
            "args": opts.get("args") or {},
            "output_contract": opts.get("output_contract", "inline"),
        }
    thread_id = opts.get("dispatch_thread_id")
    if isinstance(thread_id, str) and thread_id.strip():
        body["dispatch_thread_id"] = thread_id.strip()
    record("mcp.pipeline.async.called", pipeline=member_path)
    try:
        with make_sync_client(STARGATE_URL, timeout=_DISPATCH_TIMEOUT) as client:
            resp = client.post(
                f"{_CAPABILITY_PREFIX}{member_path}",
                json=body,
                headers=_stargate_headers(),
            )
    except httpx.ConnectError as exc:
        record("mcp.pipeline.async.failed", pipeline=member_path, error="connect_error")
        return annotate_unreachable_error(
            code="stargate_unreachable",
            message=f"Stargate not reachable: {exc}",
            service="stargate",
        )
    except httpx.HTTPError as exc:
        record("mcp.pipeline.async.failed", pipeline=member_path, error=str(exc))
        return {"error": {"code": "http_error", "message": str(exc)}}
    try:
        payload = resp.json()
    except ValueError:
        payload = {
            "error": {"code": f"http_{resp.status_code}", "message": resp.text[:500]}
        }
    if not isinstance(payload, dict):
        payload = {"result": payload}
    if resp.status_code >= 400:
        record(
            "mcp.pipeline.async.failed",
            pipeline=member_path,
            status_code=resp.status_code,
        )
        payload.setdefault("status_code", resp.status_code)
        return payload
    location = resp.headers.get("location")
    if location:
        payload.setdefault("href", location)
    record(
        "mcp.pipeline.async.dispatched",
        pipeline=member_path,
        execution_id=str(payload.get("run_id", "")),
    )
    return payload


def _pipeline_stats() -> dict[str, Any]:
    """Fetch tracker occupancy snapshot from Stargate."""
    url = "/api/v1/executions/stats"
    try:
        with make_sync_client(STARGATE_URL, timeout=_VALIDATE_TIMEOUT) as client:
            resp = client.get(url, headers=_stargate_headers())
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as exc:
        return {"error": {"code": "stargate_http_error", "message": str(exc)}}


def _pipeline_cancel(execution_id: str) -> dict[str, Any]:
    """Cancel an in-flight execution — GIW SDK dispatch first, else Stargate."""
    giw_body = _giw_cancel_dispatch(execution_id)
    if giw_body is not None:
        return giw_body
    url = f"/api/v1/executions/{execution_id}"
    try:
        with make_sync_client(STARGATE_URL, timeout=_DISPATCH_TIMEOUT) as client:
            resp = client.delete(url, headers=_stargate_headers())
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as exc:
        return {"error": {"code": "stargate_http_error", "message": str(exc)}}


def _giw_cancel_dispatch(dispatch_id: str) -> dict[str, Any] | None:
    """Relay cancel to GIW when the id is an SDK ledger row."""
    from tools.agent_bus.worker_http import _worker_base_url

    url = f"{_worker_base_url()}/api/v1/cursor/dispatch/{dispatch_id}"
    token = os.environ.get("AGENT_BUS_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with httpx.Client(timeout=_DISPATCH_TIMEOUT) as client:
            resp = client.delete(url, headers=headers)
            if resp.status_code == 404:
                return None
            if resp.content:
                body = resp.json()
            else:
                body = {"ok": True}
            if resp.status_code >= 400:
                if isinstance(body, dict):
                    body.setdefault("status_code", resp.status_code)
                return body
            return body
    except httpx.RequestError:
        return None


def _pipeline_result(execution_id: str, wait_seconds: float) -> dict[str, Any]:
    record("mcp.pipeline.result.called", execution_id=execution_id)

    wait_clamped = max(0.0, min(wait_seconds, _RESULT_MAX_WAIT))
    http_timeout = wait_clamped + _RESULT_POLL_BUFFER

    url = f"/api/v1/executions/{execution_id}"
    wait_param: float = wait_clamped
    if execution_id.startswith(_CAPABILITY_PREFIX):
        if _path_has_dotdot(execution_id):
            return {
                "error": {
                    "code": "capability_href_invalid",
                    "message": "capability result href contains a '..' segment",
                }
            }
        url = execution_id
        wait_param = int(wait_clamped)
    try:
        with make_sync_client(STARGATE_URL, timeout=http_timeout) as client:
            resp = client.get(
                url, params={"wait": wait_param}, headers=_stargate_headers()
            )
        if resp.status_code >= 400:
            try:
                return resp.json()
            except ValueError:
                return {
                    "error": {
                        "code": f"http_{resp.status_code}",
                        "message": resp.text[:500],
                    }
                }
        return resp.json()
    except httpx.ConnectError as exc:
        return annotate_unreachable_error(
            code="stargate_unreachable",
            message=f"Stargate not reachable: {exc}",
            service="stargate",
        )
    except httpx.HTTPError as exc:
        return {"error": {"code": "http_error", "message": str(exc)}}


def _pipeline_read_handle(handle: str) -> dict[str, Any]:
    """GET a Stargate job handle via the capabilities handles route."""
    encoded = quote(handle, safe="")
    if encoded in (".", ".."):
        encoded = encoded.replace(".", "%2E")
    path = f"{_CAPABILITY_PREFIX}handles/{encoded}"
    try:
        with make_sync_client(STARGATE_URL, timeout=_VALIDATE_TIMEOUT) as client:
            resp = client.get(path, headers=_stargate_headers())
    except httpx.ConnectError as exc:
        return annotate_unreachable_error(
            code="stargate_unreachable",
            message=f"Stargate not reachable: {exc}",
            service="stargate",
        )
    except httpx.HTTPError as exc:
        return {"error": {"code": "http_error", "message": str(exc)}}
    try:
        payload = resp.json()
    except ValueError:
        payload = {
            "error": {"code": f"http_{resp.status_code}", "message": resp.text[:500]}
        }
    if not isinstance(payload, dict):
        payload = {"result": payload}
    if resp.status_code >= 400:
        payload.setdefault("status_code", resp.status_code)
    return payload


def _pipeline_list(category: str | None = None) -> dict[str, Any]:
    """List capabilities; category filters use Stargate's query relay."""
    path = "/api/v1/capabilities"
    params = {"category": category} if category else None
    try:
        with make_sync_client(STARGATE_URL, timeout=_VALIDATE_TIMEOUT) as client:
            resp = client.get(path, headers=_stargate_headers(), params=params)
        if resp.status_code >= 400:
            try:
                return resp.json()
            except ValueError:
                return {
                    "error": {
                        "code": f"http_{resp.status_code}",
                        "message": resp.text[:500],
                    }
                }
        return resp.json()
    except httpx.HTTPError as exc:
        return {"error": {"code": "stargate_http_error", "message": str(exc)}}


def _pipeline_validate(pipeline_id: str) -> dict[str, Any]:
    t0 = monotonic_now()
    record("mcp.pipeline.validate.called", pipeline=pipeline_id)

    try:
        with make_sync_client(STARGATE_URL, timeout=_VALIDATE_TIMEOUT) as client:
            resp = client.get(
                "/api/v1/capabilities",
                params={"id": pipeline_id},
                headers=_stargate_headers(),
            )
    except httpx.ConnectError as e:
        return _validate_error(pipeline_id, f"Stargate not reachable: {e}")
    except httpx.HTTPError as e:
        return _validate_error(pipeline_id, f"Validation failed: {e}")

    if resp.status_code == 404:
        try:
            payload = resp.json()
        except ValueError:
            payload = {
                "error": {
                    "code": "capability_not_found",
                    "message": resp.text[:500],
                    "data": {"near_matches": []},
                }
            }
        return payload if isinstance(payload, dict) else {"error": payload}
    if resp.status_code >= 400:
        return _validate_error(pipeline_id, f"Pipeline API error: {resp.status_code}")

    info = resp.json()
    if not isinstance(info, dict):
        return _validate_error(
            pipeline_id, "Pipeline API returned invalid metadata payload."
        )
    _cache_pipeline_timeouts({pipeline_id: info})
    duration = monotonic_now() - t0
    record(
        "mcp.pipeline.validate.completed",
        pipeline=pipeline_id,
        duration_s=round(duration, 3),
    )

    return {
        "valid": True,
        "pipeline": pipeline_id,
        "errors": [],
        "steps": info.get("steps", 0),
        "models": info.get("models", []),
        "domain": info.get("domain", ""),
    }


def _writing_intake_options(options: dict[str, Any] | None) -> bool:
    opts = options or {}
    if isinstance(opts.get("intake"), dict):
        return True
    return "verbatim_notes" in opts


def register_pipeline_tools(mcp: FastMCP) -> None:
    """Register the unified ``pipeline`` tool."""
    from tools.pipeline_outbound_write import register_outbound_write_tool

    _refresh_pipeline_timeouts()
    register_outbound_write_tool(mcp)

    @mcp.tool(title="Pipeline")
    def pipeline(
        op: Literal[
            "run", "async", "result", "validate", "stats", "cancel", "list", "read"
        ],
        pipeline_id: str | None = None,
        pipeline: str | None = None,
        messages: list[dict[str, str]] | None = None,
        execution_id: str | None = None,
        options: dict[str, Any] | None = None,
        timeout: float | None = None,
        result_delivery: dict[str, Any] | None = None,
        caller_agent: str | None = None,
        wait_seconds: float = 0.0,
        category: str | None = None,
        handle: str | None = None,
    ) -> dict[str, Any]:
        """Pipeline execution and inspection — dispatches by ``op``.

        Ops:

        - ``"run"`` — sync block until pipeline completes. Returns
          ``{content, model, duration_s, execution_id?, usage?, pipeline?}``.
          ``pipeline`` mirrors Stargate when present (e.g. ``retrieval`` when
          ``options.include_retrieval_metadata`` is set). Required:
          ``pipeline_id`` (``pipeline`` is the same slot), ``messages``.
          Optional: ``options``, ``timeout`` (auto-detected from pipeline
          config when omitted). A slash id outside the satellite categories
          (``writing/writer-specialist-v1``) dispatches as that local pipeline
          with ``model`` equal to the bare member. Hot-reload:
          YAML/prompts/models reload on file change.

        - ``"async"`` — async dispatch; returns ``execution_id`` immediately.
          Required: ``pipeline_id`` (``pipeline`` is the same slot), ``messages``
          for a bare id. Optional: ``options``,
          ``result_delivery`` (``{bus_thread, bus_from_agent, bus_to_agent,
          bus_subject[, bus_brief_summary, bus_lifecycle]}`` — posts a
          pointer envelope at completion; receive then call ``op="result"``).
          Direct role-less model one-shots are FIRST-CLASS here:
          ``pipeline_id="chat-dispatch"`` (any frontier chat model via its
          native endpoint; ``options.model`` required; text / tool /
          structured output — not image/audio/video generation). For
          ROLE-based consults prefer ``team_dispatch`` (role contracts,
          default_model resolution, briefing assembly; the handler returns
          a redirect hint when a role is passed to ``chat-dispatch`` raw).
          A ``pipeline_id`` of the form ``<category>/<member>`` for a satellite
          category (e.g. ``jobs/bus-reply-watch``) POSTs ``{args, output_contract}``
          taken from ``options`` to ``/api/v1/capabilities/{category}/{member}``.
          ``messages`` is not required on that satellite path. A non-satellite
          slash id (``writing/writer-specialist-v1``, bare alias
          ``writer-specialist-v1``) always POSTs the local dispatch body with
          ``model`` set to the bare member, including when ``messages`` is
          omitted, so Stargate does not 422 on a missing ``model``. The result
          is the relay body plus ``href`` (the run href). Error bodies carry
          ``status_code``.

        - ``"result"`` — fetch or short-block on async-dispatched pipeline
          result. Returns tracker shape: ``{execution_id, pipeline, status,
          started_at, completed_at, result, error}``. Required:
          ``execution_id``. Optional: ``wait_seconds`` (server-side short-poll
          window; 0 = immediate; clamped to 60s at Stargate).
          ``execution_id`` may also be a ``/api/v1/capabilities/...`` run href
          returned by a ``<category>/<member>`` async call.

        - ``"validate"`` — validate pipeline YAML + model availability
          without consuming inference compute. Returns ``{valid, pipeline,
          steps, models, domain, errors}``. Required: ``pipeline_id``.

        - ``"stats"`` — tracker occupancy snapshot:
          ``{running, completed, failed, terminal, max_records,
          retention_seconds, oldest_terminal_age_seconds,
          oldest_running_age_seconds}``. No required params.

        - ``"cancel"`` — cancel an in-flight async-dispatched execution.
          Returns the terminal tracker record. Required: ``execution_id``.
          Idempotent: cancelling a completed execution returns it unchanged.

        - ``"read"`` — fetch Stargate job-handle metadata for a handle string
          (jobs, rag, pipeline async, or consult handles). Required:
          ``handle``. Returns the Stargate ``JobHandleReadResponse`` JSON on
          200 or the relay error body unchanged (422 ``handle_invalid``,
          etc.). One GET to ``/api/v1/capabilities/handles/{encoded}``.

        - ``"list"`` — capability catalog listing (optional ``category`` filter).

        Typical iteration flow: edit → ``op="validate"`` →
        ``quality_gate(files=[...])`` → ``op="run"`` or ``op="async"`` →
        ``observability(operation="pipeline-trace", params={"execution_id": "..."})``.
        """
        pipeline_id, alias_err = _resolve_pipeline_id(pipeline_id, pipeline)
        if alias_err is not None:
            return alias_err
        if op == "run":
            cap_id = _strip_capability_vocab_prefix(pipeline_id)
            if cap_id and "/" in cap_id:
                invalid = _capability_id_shape_error(cap_id)
                if invalid is not None:
                    return invalid
                return _capability_async(cap_id, options, messages)
            intake_mode = _writing_intake_options(options) and (
                cap_id is None
                or (cap_id and cap_id.startswith("writing/"))
                or (pipeline_id and "writer-specialist" in pipeline_id)
            )
            if not pipeline_id or (messages is None and not intake_mode):
                return {
                    "error": {
                        "code": "missing_required",
                        "message": "op=run requires pipeline_id and messages",
                    }
                }
            run_id = cap_id if cap_id is not None else pipeline_id
            return _pipeline_run(run_id, messages or [], options, timeout)
        if op == "async":
            cap_id = _strip_capability_vocab_prefix(pipeline_id)
            if cap_id and "/" in cap_id:
                invalid = _capability_id_shape_error(cap_id)
                if invalid is not None:
                    return invalid
                return _capability_async(cap_id, options, messages)
            intake_mode = _writing_intake_options(options) and (
                cap_id is None
                or (cap_id and cap_id.startswith("writing/"))
                or (pipeline_id and "writer-specialist" in pipeline_id)
            )
            if not pipeline_id or (messages is None and not intake_mode):
                return {
                    "error": {
                        "code": "missing_required",
                        "message": "op=async requires pipeline_id and messages",
                    }
                }
            return _pipeline_async(
                pipeline_id,
                messages or [],
                options,
                result_delivery,
                caller_agent,
            )
        if op == "result":
            if not execution_id:
                return {
                    "error": {
                        "code": "missing_required",
                        "message": "op=result requires execution_id",
                    }
                }
            return _pipeline_result(execution_id, wait_seconds)
        if op == "read":
            if not handle or not str(handle).strip():
                return {
                    "error": {
                        "code": "missing_required",
                        "message": "op=read requires handle",
                    }
                }
            return _pipeline_read_handle(str(handle).strip())
        if op == "list":
            return _pipeline_list(category)
        if op == "validate":
            if not pipeline_id:
                return {
                    "error": {
                        "code": "missing_required",
                        "message": "op=validate requires pipeline_id",
                    }
                }
            return _pipeline_validate(pipeline_id)
        if op == "stats":
            return _pipeline_stats()
        if op == "cancel":
            if not execution_id:
                return {
                    "error": {
                        "code": "missing_required",
                        "message": "op=cancel requires execution_id",
                    }
                }
            return _pipeline_cancel(execution_id)
        return {
            "error": {
                "code": "unknown_op",
                "message": (
                    "Unknown op: {op}. Valid: "
                    "run|async|result|validate|stats|cancel|list|read"
                ).format(op=op),
            }
        }
