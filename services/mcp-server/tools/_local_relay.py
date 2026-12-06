"""Shared HTTP relay to internal services (UDS or Docker network).

Infrastructure helper used by proxy modules and the ``local_api`` MCP tool.
"""

from __future__ import annotations

import json as _json
import logging
import os
import re
import threading
from concurrent.futures import TimeoutError as FuturesTimeoutError
from queue import Empty, Queue
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import httpx
from mcp_events import monotonic_now, record
from transport_utils import (
    DEFAULT_AGENT_BUS_URL,
    DEFAULT_CORTEX_URL,
    DEFAULT_EMAIL_BRIDGE_URL,
    make_sync_client,
    parse_rag_url,
)

from tools.pipeline import STARGATE_URL

logger = logging.getLogger(__name__)

_CONTROL_OR_SPACE = re.compile(r"[\x00-\x1f\x7f\s]")
_FORBIDDEN_PATH_ENCODINGS = re.compile(r"%(2f|5c|2e|25)", re.IGNORECASE)
_MAX_PATH_DECODE_ROUNDS = 5

_REQUEST_TIMEOUT = 30.0
# Tip fetch is index-tail (a:37201); when agent-bus wedges, burning the full
# 30s budget on last=N starves the life seat (a:38194). Fail fast. Env override
# ``MCP_RELAY_TIP_FETCH_TIMEOUT_S`` is read at resolve time (review N2 on 15287#2).
_AGENT_BUS_TIP_FETCH_TIMEOUT = 8.0
_MAX_ORPHAN_WORKERS = 4
_ROUTE_TIMEOUTS: dict[tuple[str, str, str], float] = {
    ("email-bridge", "POST", "/ingest"): 120.0,
    ("email-bridge", "POST", "/pull"): 120.0,
}
# Parameterized routes (path embeds an id) matched by suffix. review_extract
# (POST /review/{message_id}/extract) runs the probate-eml-extract pipeline —
# two sonnet stages, pipeline options.timeout_seconds=180 — so the relay budget
# must exceed the pipeline budget or the client aborts a still-running extract.
# review_dismiss has no LLM stage and stays on the default budget.
_ROUTE_SUFFIX_TIMEOUTS: list[tuple[str, str, str, float]] = [
    ("email-bridge", "POST", "/extract", 200.0),
    # Handoff wait long-polls server-side up to MAX_WAIT_SECONDS (60); the relay
    # budget must exceed it or the client aborts a still-blocking wait.
    ("agent-bus", "GET", "/wait", 320.0),
]

_STARGATE_PATH_PREFIXES = ("/api/v1/capabilities", "/api/v1/executions")

_SERVICES: dict[str, dict[str, Any]] = {
    "journal-bridge": {
        "url": "http://journal-bridge:8200",
        "token_env": "BRIDGE_TOKEN",
    },
    "agent-bus": {
        "url": DEFAULT_AGENT_BUS_URL,
        "token_env": "AGENT_BUS_TOKEN",
    },
    "cortex-api": {
        "url": DEFAULT_CORTEX_URL,
    },
    "email-bridge": {
        "url": DEFAULT_EMAIL_BRIDGE_URL,
    },
    # Unrestricted Stargate reach (Kaywan 2026-12-06): capabilities, executions,
    # mutate/admin routes (gateways enable/disable, parameters profile, etc.).
    "stargate": {
        "url": STARGATE_URL,
    },
    # Test-only registry shape for optional path_prefixes (not a live MCP target).
    "_path_prefix_fixture": {
        "url": "http://fixture.invalid",
        "path_prefixes": _STARGATE_PATH_PREFIXES,
    },
}

_orphan_workers: list[threading.Thread] = []
_orphan_lock = threading.Lock()
# Admission cap applies only to agent-bus long-poll wait routes where timed-out
# workers may remain alive until server-side wait completes; other relay traffic
# is not throttled by this reservation.
_orphan_slot_semaphore = threading.Semaphore(_MAX_ORPHAN_WORKERS)
# Per-orphan bookkeeping: worker -> (orphaned_at_monotonic, slot_token|None).
# A slot token is released exactly once (worker finally OR reclaim sweep),
# never both, so the semaphore permit count stays consistent.
_orphan_meta: dict[threading.Thread, tuple[float, _SlotToken | None]] = {}
# A worker whose httpx call neither completes nor raises (SF1, friction 23653)
# would hold its admission slot forever and, after _MAX_ORPHAN_WORKERS such
# leaks, wedge every /wait behind relay_capacity_exhausted until restart. Cap
# how long a slot may be held; past this, reclaim the permit (the leaked daemon
# thread is accepted, but the admission slot self-heals).
_ORPHAN_MAX_LIFETIME_S: float = float(
    os.getenv("MCP_RELAY_ORPHAN_MAX_LIFETIME_S", "300")
)


class RelayCapacityError(Exception):
    """Timed-out relay workers still alive and at the orphan cap."""


class _SlotToken:
    """Idempotent handle for one orphan-cap semaphore permit.

    Both the relay worker's ``finally`` and the reclaim sweep may try to release
    the same permit; ``release`` returns True only for the first caller so the
    permit is returned to the semaphore at most once.
    """

    __slots__ = ("_sem", "_released", "_lock")

    def __init__(self, sem: threading.Semaphore) -> None:
        self._sem = sem
        self._released = False
        self._lock = threading.Lock()

    def release(self) -> bool:
        with self._lock:
            if self._released:
                return False
            self._released = True
        self._sem.release()
        return True


def _truthy_query(params: dict[str, list[str]], key: str) -> bool:
    return any(value.lower() in {"1", "true", "yes"} for value in params.get(key, []))


def _is_agent_bus_tip_fetch(path: str) -> bool:
    """True for GET /turns tip windows: thread= + last=N, not mark_read.

    Compact is optional (review B1 on a:38194). mark_read stays on the default
    budget so a stall cannot orphan a server-side read-pointer move (N1).
    """
    from urllib.parse import parse_qs

    base, _, query = path.partition("?")
    if base != "/turns" or not query:
        return False
    params = parse_qs(query, keep_blank_values=True)
    if "last" not in params or "thread" not in params:
        return False
    if _truthy_query(params, "mark_read"):
        return False
    return True


def resolve_timeout(service: str, method: str, path: str) -> float:
    """Return the client budget for a local relay route.

    Exact (service, method, path) match wins; otherwise a suffix rule matches
    parameterized routes whose path embeds an id; tip-fetch last=N uses a
    short budget (env ``MCP_RELAY_TIP_FETCH_TIMEOUT_S``); otherwise default.
    """
    method = method.upper()
    exact = _ROUTE_TIMEOUTS.get((service, method, path))
    if exact is not None:
        return exact
    path_no_query = path.split("?", 1)[0]
    for svc, mth, suffix, timeout in _ROUTE_SUFFIX_TIMEOUTS:
        if service == svc and method == mth and path_no_query.endswith(suffix):
            return timeout
    if service == "agent-bus" and method == "GET" and _is_agent_bus_tip_fetch(path):
        return float(
            os.getenv(
                "MCP_RELAY_TIP_FETCH_TIMEOUT_S",
                str(_AGENT_BUS_TIP_FETCH_TIMEOUT),
            )
        )
    return _REQUEST_TIMEOUT


def _reset_orphan_workers_for_tests() -> None:
    """Clear timed-out worker registry and orphan-slot reservations (tests only)."""
    global _orphan_workers, _orphan_slot_semaphore, _orphan_meta
    with _orphan_lock:
        _orphan_workers = []
        _orphan_meta = {}
    _orphan_slot_semaphore = threading.Semaphore(_MAX_ORPHAN_WORKERS)


def _route_requires_orphan_cap(service: str, method: str, path: str) -> bool:
    """Return True for agent-bus GET long-poll wait routes under the orphan cap."""
    if service != "agent-bus" or method.upper() != "GET":
        return False
    return path.split("?", 1)[0].endswith("/wait")


def _reclaim_expired_orphans() -> None:
    """Drop dead orphan workers and reclaim slots held past the lifetime cap.

    Dead workers normally released their slot in ``_relay_worker``'s finally;
    we still call ``slot.release()`` (idempotent) so a finally-skipped death
    cannot leak a permit. A worker still alive past ``_ORPHAN_MAX_LIFETIME_S``
    is treated as permanently stuck: its admission slot is reclaimed so the
    /wait route recovers capacity.
    """
    now = monotonic_now()
    with _orphan_lock:
        survivors: list[threading.Thread] = []
        for worker in _orphan_workers:
            meta = _orphan_meta.get(worker)
            if meta is None:
                logger.warning(
                    "orphan worker missing meta bookkeeping; dropping %s",
                    worker.name,
                )
                continue
            orphaned_at, slot = meta
            if not worker.is_alive():
                # Idempotent: normally finally already released; belt-and-braces
                # if the worker died without running finally (Fable F4).
                if slot is not None:
                    slot.release()
                _orphan_meta.pop(worker, None)
                continue
            if now - orphaned_at >= _ORPHAN_MAX_LIFETIME_S:
                if slot is not None:
                    slot.release()
                _orphan_meta.pop(worker, None)
                continue
            survivors.append(worker)
        _orphan_workers[:] = survivors


def _acquire_orphan_slot() -> _SlotToken:
    _reclaim_expired_orphans()
    sem = _orphan_slot_semaphore
    if not sem.acquire(blocking=False):
        raise RelayCapacityError(
            f"relay orphan worker cap reached ({_MAX_ORPHAN_WORKERS})"
        )
    return _SlotToken(sem)


def _register_orphan_worker(worker: threading.Thread, slot: _SlotToken | None) -> None:
    with _orphan_lock:
        _orphan_workers.append(worker)
        _orphan_meta[worker] = (monotonic_now(), slot)


def _relay_worker(
    *,
    service_url: str,
    request_timeout: float,
    method: str,
    path: str,
    json_body: dict[str, Any] | None,
    headers: dict[str, str],
    result_queue: Queue[tuple[str, Any]],
    slot: _SlotToken | None,
) -> None:
    client: httpx.Client | None = None
    kind: str | None = None
    payload: Any = None
    try:
        client = make_sync_client(service_url, timeout=request_timeout)
        try:
            response = client.request(method, path, json=json_body, headers=headers)
            kind = "ok"
            payload = response
        except BaseException as exc:
            kind = "err"
            payload = exc
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                logger.warning(
                    "relay worker: client.close() failed for %s %s",
                    method,
                    path,
                    exc_info=True,
                )
        if kind is not None:
            result_queue.put((kind, payload))
        if slot is not None:
            slot.release()


def _request_with_wall_clock(
    *,
    service_url: str,
    request_timeout: float,
    method: str,
    path: str,
    json_body: dict[str, Any] | None,
    headers: dict[str, str],
    wall_clock_s: float,
    enforce_orphan_cap: bool = False,
) -> httpx.Response:
    """Run a blocking relay under a hard wall-clock ceiling.

    A daemon worker owns ``make_sync_client``, ``client.request``, and
    ``client.close``. The caller returns or raises at ``wall_clock_s`` without
    synchronously closing the client or joining a timed-out worker. Timed-out
    workers remain tracked until they exit; agent-bus long-poll wait routes
    reserve an orphan slot before worker start so concurrent timeouts cannot
    exceed ``_MAX_ORPHAN_WORKERS`` live workers.
    """
    slot = _acquire_orphan_slot() if enforce_orphan_cap else None

    result_queue: Queue[tuple[str, Any]] = Queue(maxsize=1)
    worker = threading.Thread(
        target=_relay_worker,
        kwargs={
            "service_url": service_url,
            "request_timeout": request_timeout,
            "method": method,
            "path": path,
            "json_body": json_body,
            "headers": headers,
            "result_queue": result_queue,
            "slot": slot,
        },
        daemon=True,
    )
    try:
        worker.start()
    except BaseException:
        # Acquire→start failure must not leak the admission permit (Fable F5):
        # the worker never runs finally, and the sweep never sees an unregistered
        # worker, so release here or the slot is gone until restart.
        if slot is not None:
            slot.release()
        raise

    try:
        kind, payload = result_queue.get(timeout=wall_clock_s)
    except Empty:
        _register_orphan_worker(worker, slot)
        raise FuturesTimeoutError(
            f"relay wall-clock budget exceeded ({wall_clock_s}s)"
        ) from None

    if kind == "err":
        raise payload
    return payload


def _path_error(message: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": message, "code": "relay_path_invalid"}
    payload.update(extra)
    return payload


def _fully_percent_decode(path_part: str) -> tuple[str | None, dict[str, Any] | None]:
    current = path_part
    for _ in range(_MAX_PATH_DECODE_ROUNDS):
        decoded = unquote(current)
        if decoded == current:
            return decoded, None
        current = decoded
    if unquote(current) != current:
        return None, _path_error("path percent-encoding exceeds decode depth")
    return current, None


def _normalize_decoded_path(path_part: str) -> str | None:
    """Normalize a fully decoded path; None when ``..`` escapes root or ``//`` present."""
    if not path_part.startswith("/"):
        return None
    if path_part == "/":
        return "/"
    segments = path_part.split("/")
    stack: list[str] = []
    for segment in segments[1:]:
        if segment == "":
            return None
        if segment == ".":
            continue
        if segment == "..":
            if not stack:
                return None
            stack.pop()
            continue
        stack.append(segment)
    return "/" + "/".join(stack) if stack else "/"


def _validate_relay_path(path: str) -> tuple[str | None, dict[str, Any] | None]:
    """Reject absolute URLs, traversal encodings, and non-canonical paths before I/O."""
    if not path or not isinstance(path, str):
        return None, _path_error("path must be a non-empty string")
    if path.startswith("//"):
        return None, _path_error("path must not be a scheme-relative URL")
    slash = path.find("/")
    if slash != 0 or (len(path) > 1 and path[1] == "/"):
        return None, _path_error("path must start with a single /")
    path_part, sep, query = path.partition("?")
    if _CONTROL_OR_SPACE.search(path_part):
        return None, _path_error(
            "path must not contain control characters or whitespace"
        )
    if "\\" in path_part:
        return None, _path_error("path must not contain backslashes")
    if "://" in path_part:
        return None, _path_error(
            "path must be a relative reference, not an absolute URL"
        )
    if "@" in path_part:
        return None, _path_error("path must not contain @")
    if _FORBIDDEN_PATH_ENCODINGS.search(path_part):
        return None, _path_error(
            "path must not contain encoded slash, backslash, dot, or percent"
        )
    decoded, decode_err = _fully_percent_decode(path_part)
    if decode_err is not None:
        return None, decode_err
    assert decoded is not None
    try:
        decoded.encode("ascii")
    except UnicodeEncodeError:
        return None, _path_error("path must be ASCII after decoding")
    if "\\" in decoded or _CONTROL_OR_SPACE.search(decoded):
        return None, _path_error("decoded path must not contain backslash or controls")
    if ";" in decoded or "//" in decoded:
        return None, _path_error("decoded path must not contain ; or //")
    if "://" in decoded:
        return None, _path_error("decoded path must not contain a scheme")
    normalized = _normalize_decoded_path(decoded)
    if normalized is None:
        return None, _path_error("path must not escape above the root with .. segments")
    if normalized != decoded:
        return None, _path_error("path must be canonical after full percent-decoding")
    canonical = f"{decoded}{sep}{query}" if sep else decoded
    return canonical, None


def _service_endpoint_parts(service_url: str) -> tuple[str, str | None, int | None]:
    """Return (scheme, hostname, port) for the relay transport base URL."""
    _uds, base_url = parse_rag_url(service_url)
    parsed = urlparse(
        base_url if not service_url.startswith("unix://") else "http://localhost"
    )
    host = parsed.hostname or "localhost"
    scheme = parsed.scheme or "http"
    if parsed.port is not None:
        port = parsed.port
    elif scheme == "https":
        port = 443
    else:
        port = 80
    if not service_url.startswith("unix://"):
        parsed_svc = urlparse(service_url.rstrip("/"))
        host = parsed_svc.hostname or host
        scheme = parsed_svc.scheme or scheme
        if parsed_svc.port is not None:
            port = parsed_svc.port
        elif parsed_svc.scheme == "https":
            port = 443
        elif parsed_svc.scheme in {"http", ""}:
            port = 80 if parsed_svc.port is None else parsed_svc.port
    return scheme, host, port


def _assert_joined_target(
    service_url: str, request_path: str
) -> tuple[str | None, dict[str, Any] | None]:
    """Join base + path and verify the result cannot leave the configured service host."""
    path_part = request_path.split("?", 1)[0]
    if not path_part.startswith("/"):
        return None, _path_error("path must start with /")
    base_for_join = service_url.rstrip("/") + "/"
    if service_url.startswith("unix://"):
        base_for_join = "http://localhost/"
    joined = urljoin(base_for_join, path_part.lstrip("/"))
    if "?" in request_path:
        joined = f"{joined.split('?', 1)[0]}?{request_path.split('?', 1)[1]}"
    joined_path = urlparse(joined)
    exp_scheme, exp_host, exp_port = _service_endpoint_parts(service_url)
    if joined_path.scheme != exp_scheme:
        return None, _path_error(
            "joined request URL scheme does not match service base"
        )
    if (joined_path.hostname or "") != (exp_host or ""):
        return None, _path_error("joined request URL host does not match service base")
    joined_port = joined_path.port
    if joined_port is None:
        joined_port = 443 if joined_path.scheme == "https" else 80
    if joined_port != exp_port:
        return None, _path_error("joined request URL port does not match service base")
    return request_path, None


def _path_allowed_for_service(
    service: str, request_path: str, svc_config: dict[str, Any]
) -> dict[str, Any] | None:
    prefixes = svc_config.get("path_prefixes")
    if not prefixes:
        return None
    path_part = request_path.split("?", 1)[0]
    for prefix in prefixes:
        if path_part == prefix or path_part.startswith(prefix + "/"):
            return None
    return {
        "error": "Path not allowed for this service",
        "code": "relay_path_not_allowed",
        "allowed_prefixes": list(prefixes),
        "service": service,
    }


def _request_headers(
    service: str,
    svc_config: dict[str, Any],
    token: str | None,
) -> dict[str, str]:
    """Build outbound headers for a relay target.

    Stargate uses the same surface header as ``tools.pipeline`` (no bearer env).
    """
    token_env = svc_config.get("token_env", "")
    bearer: str | None = None
    if token_env:
        bearer = token or os.environ.get(token_env, "")
    elif token:
        if service == "stargate":
            raise ValueError("caller token is not permitted for stargate relay")
        # Ignore caller token for other tokenless services (e.g. cortex-api).
    else:
        bearer = None
    headers: dict[str, str] = {}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    if service == "stargate":
        from tools.pipeline import _stargate_headers

        headers = {**_stargate_headers(), **headers}
    return headers


def relay(
    service: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Forward an HTTP request to an internal service (UDS or Docker network).

    Returns:
        Parsed JSON response from the service, or ``{"error": "<message>"}``.
    """
    method = method.upper()
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        return {"error": f"Unsupported HTTP method: {method!r}"}

    if isinstance(body, str):
        try:
            body = _json.loads(body)
        except (ValueError, TypeError):
            return {"error": f"body is a string but not valid JSON: {body[:200]}"}

    svc_config = _SERVICES.get(service)
    if svc_config is None:
        return {
            "error": (f"Unknown service: {service!r}. Available: {sorted(_SERVICES)}")
        }

    if service == "stargate" and isinstance(token, str) and token.strip():
        return {
            "error": "Caller token is not permitted for stargate relay",
            "code": "relay_token_not_allowed",
            "service": service,
        }

    canonical_path, path_err = _validate_relay_path(path)
    if path_err is not None:
        return path_err
    assert canonical_path is not None

    prefix_err = _path_allowed_for_service(service, canonical_path, svc_config)
    if prefix_err is not None:
        return prefix_err

    service_url = svc_config["url"]
    request_path, target_err = _assert_joined_target(service_url, canonical_path)
    if target_err is not None:
        return target_err
    assert request_path is not None

    request_timeout = resolve_timeout(service, method, request_path)

    def _record_failed(
        *,
        error: str,
        duration: float,
        status: int | None = None,
        detail: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "service": service,
            "method": method,
            "path": request_path,
            "error": error,
            "duration_s": round(duration, 3),
            "timeout_s": request_timeout,
            **({"status": status} if status is not None else {}),
            **({"detail": detail} if detail else {}),
        }
        record("mcp.local.api.failed", **payload)

    t0 = monotonic_now()
    record(
        "mcp.local.api.called",
        service=service,
        method=method,
        path=request_path,
        timeout_s=request_timeout,
    )

    try:
        try:
            headers = _request_headers(service, svc_config, token)
        except Exception as exc:
            duration = monotonic_now() - t0
            _record_failed(
                error="relay_headers_failed",
                duration=duration,
                detail=str(exc),
            )
            return {
                "error": "Failed to build relay request headers",
                "code": "relay_headers_failed",
                "service": service,
                "detail": str(exc),
            }
        try:
            response = _request_with_wall_clock(
                service_url=service_url,
                request_timeout=request_timeout,
                method=method,
                path=request_path,
                json_body=body,
                headers=headers,
                wall_clock_s=request_timeout,
                enforce_orphan_cap=_route_requires_orphan_cap(
                    service, method, request_path
                ),
            )
        except RelayCapacityError as exc:
            duration = monotonic_now() - t0
            _record_failed(
                error="relay_capacity_exhausted",
                duration=duration,
                detail=str(exc),
            )
            return {"error": "Local relay capacity exhausted; retry later"}
        except FuturesTimeoutError as exc:
            duration = monotonic_now() - t0
            _record_failed(
                error="wall_clock_timeout",
                duration=duration,
                detail=str(exc) or f"no twin within {request_timeout}s",
            )
            return {"error": f"Request to {service} timed out"}

        duration = monotonic_now() - t0

        if response.status_code >= 400:
            _record_failed(
                error="http_error",
                status=response.status_code,
                duration=duration,
            )
            err: dict[str, Any] = {
                "error": f"HTTP {response.status_code}",
                "status_code": response.status_code,
                "body": response.text,
            }
            # Surface structured FastAPI `detail` payloads (e.g. 413
            # body_too_large) so callers can discriminate on `reason`
            # without parsing the body string.
            try:
                parsed_err = response.json()
            except Exception:
                parsed_err = None
            if isinstance(parsed_err, dict):
                detail_value = parsed_err.get("detail")
                if detail_value is not None:
                    err["detail"] = detail_value
            return err

        try:
            parsed = response.json()
        except Exception as exc:
            logger.warning(
                "Failed to parse JSON response from %s %s %s: %s",
                service,
                method,
                path,
                exc,
                exc_info=True,
            )
            _record_failed(
                error="invalid_json",
                status=response.status_code,
                duration=duration,
                detail=str(exc),
            )
            return {
                "error": "Invalid JSON response",
                "detail": str(exc),
                "text": response.text,
            }

        record(
            "mcp.local.api.completed",
            service=service,
            method=method,
            path=request_path,
            status=response.status_code,
            duration_s=round(duration, 3),
            timeout_s=request_timeout,
        )
        return parsed

    except httpx.RequestError as exc:
        duration = monotonic_now() - t0
        if isinstance(exc, httpx.ConnectError):
            _record_failed(error="connect_error", duration=duration, detail=str(exc))
            return {"error": f"Connection failed to {service}"}
        if isinstance(exc, httpx.TimeoutException):
            _record_failed(error="timeout", duration=duration, detail=str(exc))
            return {"error": f"Request to {service} timed out"}
        _record_failed(error="request_error", duration=duration, detail=str(exc))
        return {"error": f"Request to {service} failed"}
    except Exception as exc:
        duration = monotonic_now() - t0
        logger.error("local_api relay to %s failed: %s", service, exc, exc_info=True)
        _record_failed(error="unexpected_error", duration=duration, detail=str(exc))
        return {"error": f"Relay to {service} failed: {exc}"}
