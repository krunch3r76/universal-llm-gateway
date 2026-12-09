"""Per-store pipeline / CDP / bus observations and §5 merge for UUID handles (S4)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_bus_store.producer_projection import classify_producer_link
from claude_bundles.cdp_registry.execution_state import IN_FLIGHT_STATES
from transport_utils import make_async_client
from universal_logging import get_logger
from universal_protocol.status_basis import (
    SOURCE_CDP_ASK_EXECUTION_STORE,
    SOURCE_CDP_REGISTRY_EXECUTION_STATE,
    SOURCE_PIPELINE_DISPATCH_JOURNAL,
    SOURCE_PIPELINE_TRACKER,
    SOURCE_THREAD_DISPATCH_LINKS,
)

from systems.pipeline.core.execution.async_tracker import PipelineExecutionRecord
from systems.pipeline.core.execution.dispatch_journal import fetch_record

from ...stargate_core import StargateProxy
from .execution_authority_read import AuthorityReadResult, read_execution_authority
from .execution_monitor import tracker_monitor_payload
from .job_handle_read import (
    HandleKind,
    HandleState,
    JobHandleReadResponse,
    SourceConsultedRow,
    _handler_as_of,
)
from .pipelines_dispatch import _get_tracker

logger = get_logger(__name__)

KNOWN_F3: frozenset[HandleState] = frozenset(
    {"running", "done", "failed", "idle", "lost"}
)
_TRACKER_JOURNAL_MAP: dict[str, HandleState] = {
    "running": "running",
    "completed": "done",
    "failed": "failed",
}
_CDP_REGISTRY_MAP: dict[str, HandleState] = {
    "seated": "running",
    "streaming": "running",
    "awaiting_wake": "idle",
    "finished": "done",
    "failed": "failed",
    "aborted": "failed",
}
_CDP_STORE_MAP: dict[str, HandleState] = {
    "pending": "running",
    "running": "running",
    "completed": "done",
    "failed": "failed",
    "aborted": "failed",
}
_STORE_ORDER: tuple[str, ...] = (
    SOURCE_PIPELINE_TRACKER,
    SOURCE_PIPELINE_DISPATCH_JOURNAL,
    SOURCE_CDP_REGISTRY_EXECUTION_STATE,
    SOURCE_CDP_ASK_EXECUTION_STORE,
    SOURCE_THREAD_DISPATCH_LINKS,
)
_STORE_DOWN_REASONS: frozenset[str] = frozenset(
    {
        "pipeline_system_unavailable",
        "project_ask_url_unset",
        "transport_error",
        "agent_bus_unreachable",
    }
)
_BUS_HTTP_TIMEOUT_S = 10.0


def _local_ready(proxy: StargateProxy | None) -> bool:
    return (
        proxy is not None
        and proxy.pipeline_registry is not None
        and proxy.is_pipeline_system_ready
    )


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _row_missing(source: str, *, as_of: str | None = None) -> SourceConsultedRow:
    return SourceConsultedRow(
        source=source,
        status=None,
        state="unknown",
        as_of=as_of or _utc_now_iso(),
        reason="row_missing",
    )


def _map_tracker_journal_native(
    native: str,
) -> tuple[HandleState, str | None]:
    mapped = _TRACKER_JOURNAL_MAP.get(native)
    if mapped is not None:
        return mapped, None
    return "unknown", "unmapped_native_state"


@dataclass(slots=True)
class _Observation:
    row: SourceConsultedRow
    votes: bool
    bus_route_hit: bool = False


def observe_pipeline_not_ready() -> _Observation:
    row = SourceConsultedRow(
        source=SOURCE_PIPELINE_TRACKER,
        status=None,
        state="unknown",
        as_of=_handler_as_of(),
        reason="pipeline_system_unavailable",
    )
    return _Observation(row=row, votes=False)


async def observe_tracker(
    execution_id: str,
    tracker: Any,
) -> _Observation:
    record: PipelineExecutionRecord | None = await tracker.wait_for_terminal(
        execution_id, 0.0
    )
    if record is None:
        return _Observation(
            row=_row_missing(SOURCE_PIPELINE_TRACKER),
            votes=False,
        )
    payload = tracker_monitor_payload(record)
    native = str(payload.get("status") or record.status)
    state, reason = _map_tracker_journal_native(native)
    as_of = str(payload.get("as_of") or _utc_now_iso())
    row = SourceConsultedRow(
        source=SOURCE_PIPELINE_TRACKER,
        status=native,
        state=state,
        as_of=as_of,
        reason=reason,
    )
    votes = state in KNOWN_F3
    return _Observation(row=row, votes=votes)


async def observe_journal(
    execution_id: str,
    *,
    event_bus: Any | None,
) -> _Observation:
    try:
        journal_record = await fetch_record(execution_id, event_bus=event_bus)
    except Exception as exc:
        logger.warning(
            "dispatch journal read failed for handle observation: %s",
            type(exc).__name__,
        )
        row = SourceConsultedRow(
            source=SOURCE_PIPELINE_DISPATCH_JOURNAL,
            status=None,
            state="unknown",
            as_of=_utc_now_iso(),
            reason="pipeline_system_unavailable",
        )
        return _Observation(row=row, votes=False)
    if journal_record is None:
        return _Observation(
            row=_row_missing(SOURCE_PIPELINE_DISPATCH_JOURNAL),
            votes=False,
        )
    native = journal_record.get("status")
    if not isinstance(native, str):
        row = SourceConsultedRow(
            source=SOURCE_PIPELINE_DISPATCH_JOURNAL,
            status=None,
            state="unknown",
            as_of=str(journal_record.get("as_of") or _utc_now_iso()),
            reason="unmapped_native_state",
        )
        return _Observation(row=row, votes=False)
    state, reason = _map_tracker_journal_native(native)
    as_of = str(journal_record.get("as_of") or _utc_now_iso())
    row = SourceConsultedRow(
        source=SOURCE_PIPELINE_DISPATCH_JOURNAL,
        status=native,
        state=state,
        as_of=as_of,
        reason=reason,
    )
    votes = state in KNOWN_F3
    return _Observation(row=row, votes=votes)


def _registry_as_of(authority: dict[str, Any], entry: dict[str, Any]) -> str:
    updated = entry.get("updated_at")
    if isinstance(updated, (int, float)):
        return (
            datetime.fromtimestamp(float(updated), tz=UTC)
            .isoformat()
            .replace("+00:00", "Z")
        )
    as_of = authority.get("as_of")
    return str(as_of) if isinstance(as_of, str) else _utc_now_iso()


def _map_cdp_registry(
    authority: dict[str, Any],
) -> SourceConsultedRow:
    entry = authority.get("execution_state")
    if not isinstance(entry, dict):
        return _row_missing(SOURCE_CDP_REGISTRY_EXECUTION_STATE)
    native = str(entry.get("state") or "")
    freshness = authority.get("execution_state_freshness")
    as_of = _registry_as_of(authority, entry)
    if freshness == "expired_by_ttl" and native in IN_FLIGHT_STATES:
        return SourceConsultedRow(
            source=SOURCE_CDP_REGISTRY_EXECUTION_STATE,
            status=native,
            state="unknown",
            as_of=as_of,
            reason="execution_state_expired_by_ttl",
        )
    if native == "transferred":
        return SourceConsultedRow(
            source=SOURCE_CDP_REGISTRY_EXECUTION_STATE,
            status=native,
            state="unknown",
            as_of=as_of,
            reason="execution_state_transferred",
        )
    if native == "expired":
        return SourceConsultedRow(
            source=SOURCE_CDP_REGISTRY_EXECUTION_STATE,
            status=native,
            state="unknown",
            as_of=as_of,
            reason="execution_state_expired",
        )
    mapped = _CDP_REGISTRY_MAP.get(native)
    if mapped is not None:
        return SourceConsultedRow(
            source=SOURCE_CDP_REGISTRY_EXECUTION_STATE,
            status=native,
            state=mapped,
            as_of=as_of,
            reason=None,
        )
    return SourceConsultedRow(
        source=SOURCE_CDP_REGISTRY_EXECUTION_STATE,
        status=native or None,
        state="unknown",
        as_of=as_of,
        reason="unmapped_native_state",
    )


def _map_cdp_store(authority: dict[str, Any]) -> SourceConsultedRow:
    store = authority.get("store")
    if not isinstance(store, dict):
        return _row_missing(SOURCE_CDP_ASK_EXECUTION_STORE)
    raw_status = store.get("status")
    as_of = str(authority.get("as_of") or _utc_now_iso())
    if raw_status is None or raw_status == "":
        return SourceConsultedRow(
            source=SOURCE_CDP_ASK_EXECUTION_STORE,
            status=None,
            state="unknown",
            as_of=as_of,
            reason="store_status_missing",
        )
    native = str(raw_status)
    mapped = _CDP_STORE_MAP.get(native)
    if mapped is not None:
        return SourceConsultedRow(
            source=SOURCE_CDP_ASK_EXECUTION_STORE,
            status=native,
            state=mapped,
            as_of=as_of,
            reason=None,
        )
    return SourceConsultedRow(
        source=SOURCE_CDP_ASK_EXECUTION_STORE,
        status=native,
        state="unknown",
        as_of=as_of,
        reason="unmapped_native_state",
    )


def observe_cdp_authority_down(result: AuthorityReadResult) -> _Observation:
    reason = result.reason or "transport_error"
    row = SourceConsultedRow(
        source=SOURCE_CDP_REGISTRY_EXECUTION_STATE,
        status=None,
        state="unknown",
        as_of=_utc_now_iso(),
        reason=reason,
    )
    if isinstance(reason, str) and reason.startswith("transport_error"):
        logger.warning(
            "cdp authority read failed for handle observation: transport_error",
        )
    elif isinstance(reason, str) and reason.startswith("http_"):
        logger.warning(
            "cdp authority read failed for handle observation: %s",
            reason,
        )
    else:
        logger.warning(
            "cdp authority read failed for handle observation: %s",
            reason,
        )
    return _Observation(row=row, votes=False)


async def observe_cdp(execution_id: str) -> list[_Observation]:
    try:
        result = await read_execution_authority(execution_id)
    except Exception as exc:
        result = AuthorityReadResult(
            ok=False,
            payload=None,
            reason=f"transport_error:{type(exc).__name__}",
            degraded=True,
        )
    if not result.ok:
        return [observe_cdp_authority_down(result)]
    authority = result.payload if isinstance(result.payload, dict) else {}
    registry_row = _map_cdp_registry(authority)
    store_row = _map_cdp_store(authority)
    registry_hit = registry_row.reason != "row_missing"
    registry_votes = registry_row.state in KNOWN_F3 and registry_row.reason is None
    store_votes = (
        store_row.state in KNOWN_F3
        and store_row.reason is None
        and not registry_hit
    )
    return [
        _Observation(row=registry_row, votes=registry_votes),
        _Observation(
            row=store_row,
            votes=store_votes,
        ),
    ]


def _is_miss_row(row: SourceConsultedRow) -> bool:
    return row.reason in ("row_missing", "no_row", "execution_omitted")


def _bus_miss_row(reason: str) -> SourceConsultedRow:
    return SourceConsultedRow(
        source=SOURCE_THREAD_DISPATCH_LINKS,
        status=None,
        state="unknown",
        as_of=_utc_now_iso(),
        reason=reason,
    )


def _bus_store_down_row() -> SourceConsultedRow:
    return SourceConsultedRow(
        source=SOURCE_THREAD_DISPATCH_LINKS,
        status=None,
        state="unknown",
        as_of=_utc_now_iso(),
        reason="agent_bus_unreachable",
    )


def _map_bus_classify(classified: dict[str, Any]) -> tuple[SourceConsultedRow, bool]:
    """Map classify_producer_link output to a handle observation row."""
    prod_state = classified.get("state")
    terminal_status = classified.get("terminal_status")
    liveness = classified.get("liveness_reason")
    as_of = _utc_now_iso()

    if prod_state == "in_flight":
        row = SourceConsultedRow(
            source=SOURCE_THREAD_DISPATCH_LINKS,
            status="in_flight",
            state="running",
            as_of=as_of,
            reason=None,
        )
        return row, True

    if prod_state == "terminal":
        native = str(terminal_status or "")
        if native == "completed":
            mapped: HandleState = "done"
        elif native in {"failed", "cancelled"}:
            mapped = "failed"
        else:
            mapped = "unknown"
        reason = None if mapped in KNOWN_F3 else "unmapped_native_state"
        row = SourceConsultedRow(
            source=SOURCE_THREAD_DISPATCH_LINKS,
            status=native or None,
            state=mapped,
            as_of=as_of,
            reason=reason,
        )
        votes = mapped in KNOWN_F3 and reason is None
        return row, votes

    row_reason = liveness if isinstance(liveness, str) else "no_liveness_signal"
    row = SourceConsultedRow(
        source=SOURCE_THREAD_DISPATCH_LINKS,
        status=None,
        state="unknown",
        as_of=as_of,
        reason=row_reason,
    )
    return row, False


def _is_dispatch_link_body(body: Any) -> bool:
    """True when a 200 body has the DispatchLinkByExecution wire shape."""
    if not isinstance(body, dict):
        return False
    if not isinstance(body.get("thread_id"), str) or not body["thread_id"]:
        return False
    if not isinstance(body.get("pipeline_id"), str):
        return False
    for key in ("terminal_status", "terminal_at", "linked_at"):
        value = body.get(key)
        if value is not None and not isinstance(value, str):
            return False
    return True


async def observe_bus(execution_id: str, tracker: Any) -> _Observation:
    """Single GET /dispatch-links observation; never raises to the handle route."""
    try:
        url = getattr(tracker, "_agent_bus_url", None)
        token = getattr(tracker, "_agent_bus_token", None)
    except Exception as exc:
        logger.warning(
            "bus dispatch-link config read failed for handle observation: %s",
            type(exc).__name__,
        )
        return _Observation(row=_bus_store_down_row(), votes=False, bus_route_hit=False)
    if not url or not token:
        return _Observation(row=_bus_store_down_row(), votes=False, bus_route_hit=False)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with make_async_client(url, timeout=_BUS_HTTP_TIMEOUT_S) as client:
            link_resp = await client.get(
                f"/dispatch-links/{execution_id}",
                headers=headers,
            )
    except Exception as exc:
        logger.warning(
            "bus dispatch-link read failed for handle observation: %s",
            type(exc).__name__,
        )
        return _Observation(row=_bus_store_down_row(), votes=False, bus_route_hit=False)

    if link_resp.status_code == 404:
        return _Observation(
            row=_bus_miss_row("no_row"),
            votes=False,
            bus_route_hit=False,
        )
    if link_resp.status_code != 200:
        logger.warning(
            "bus dispatch-link lookup returned %s",
            link_resp.status_code,
        )
        return _Observation(row=_bus_store_down_row(), votes=False, bus_route_hit=False)

    try:
        body = link_resp.json()
    except Exception:
        return _Observation(row=_bus_store_down_row(), votes=False, bus_route_hit=False)
    if not _is_dispatch_link_body(body):
        logger.warning("bus dispatch-link lookup returned a malformed 200 body")
        return _Observation(row=_bus_store_down_row(), votes=False, bus_route_hit=False)

    classified = classify_producer_link(
        execution_id=execution_id,
        dispatch_links=[{**body, "execution_id": execution_id}],
        liveness_witness=None,
    )
    row, votes = _map_bus_classify(classified)
    return _Observation(row=row, votes=votes, bus_route_hit=True)


def _pipeline_store_hit(row: SourceConsultedRow) -> bool:
    if row.source not in (
        SOURCE_PIPELINE_TRACKER,
        SOURCE_PIPELINE_DISPATCH_JOURNAL,
    ):
        return False
    if _is_miss_row(row):
        return False
    if _reason_class(row.reason) == "store_down":
        return False
    return row.reason is None or _reason_class(row.reason) == "state"


def _resolve_handle_kind(
    rows: list[SourceConsultedRow],
    *,
    bus_route_hit: bool,
) -> HandleKind:
    if any(_pipeline_store_hit(row) for row in rows):
        return "pipeline_async"
    if bus_route_hit:
        return "team_dispatch"
    return "pipeline_async"


def _reason_class(reason: str | None) -> str:
    if reason is None:
        return "state"
    if reason == "row_missing":
        return "miss"
    if reason in _STORE_DOWN_REASONS or (
        isinstance(reason, str) and reason.startswith("http_")
    ):
        return "store_down"
    if reason.startswith("transport_error"):
        return "store_down"
    return "state"


def _normalize_top_level_reason(row_reason: str) -> str:
    if row_reason.startswith("transport_error"):
        return "transport_error"
    return row_reason


def _composite_source(rows: list[SourceConsultedRow]) -> str:
    present = {row.source for row in rows}
    ordered = [name for name in _STORE_ORDER if name in present]
    return ";".join(ordered)


def merge_execution_observations(
    handle: str,
    observations: list[_Observation],
    *,
    single_row_path: bool = False,
) -> JobHandleReadResponse:
    """Apply §5 merge across tracker, journal, CDP, and bus observations."""
    rows = [obs.row for obs in observations]
    bus_route_hit = any(obs.bus_route_hit for obs in observations)
    kind = _resolve_handle_kind(rows, bus_route_hit=bus_route_hit)
    if single_row_path:
        row = rows[0]
        return JobHandleReadResponse(
            handle=handle,
            kind=kind,
            state=row.state,
            status=row.status,
            source=row.source,
            as_of=row.as_of,
            reason=row.reason,
            sources_consulted=[row],
        )

    voting: list[tuple[SourceConsultedRow, HandleState]] = []
    for obs in observations:
        if obs.votes and obs.row.state in KNOWN_F3:
            voting.append((obs.row, obs.row.state))

    known_states = {state for _, state in voting}
    sources_list = rows if len(rows) > 1 else []

    if len(known_states) > 1:
        return JobHandleReadResponse(
            handle=handle,
            kind=kind,
            state="unknown",
            status=None,
            source=_composite_source(rows),
            as_of=_handler_as_of(),
            reason="conflicting_observations",
            sources_consulted=sources_list,
        )

    if len(known_states) == 1:
        agreed = known_states.pop()
        label_row: SourceConsultedRow | None = None
        for source_name in _STORE_ORDER:
            for row, state in voting:
                if row.source == source_name and state == agreed:
                    label_row = row
                    break
            if label_row is not None:
                break
        if label_row is None:
            label_row = voting[0][0]
        return JobHandleReadResponse(
            handle=handle,
            kind=kind,
            state=agreed,
            status=label_row.status,
            source=label_row.source,
            as_of=label_row.as_of,
            reason=None,
            sources_consulted=sources_list,
        )

    non_miss = [r for r in rows if not _is_miss_row(r)]
    if not non_miss:
        return JobHandleReadResponse(
            handle=handle,
            kind=kind,
            state="unknown",
            status=None,
            source=_composite_source(rows),
            as_of=_handler_as_of(),
            reason="execution_id_expired_or_unknown",
            sources_consulted=sources_list,
        )

    top_reasons: list[str] = []
    seen: set[str] = set()
    for source_name in _STORE_ORDER:
        for row in rows:
            if row.source != source_name or _is_miss_row(row):
                continue
            if row.reason is None:
                continue
            cls = _reason_class(row.reason)
            if cls == "miss":
                continue
            token = _normalize_top_level_reason(row.reason)
            if token not in seen:
                seen.add(token)
                top_reasons.append(token)

    if (
        len(top_reasons) == 1
        and top_reasons[0] == "execution_state_expired_by_ttl"
        and all(
            _is_miss_row(r)
            or r.reason == "execution_state_expired_by_ttl"
            for r in rows
        )
    ):
        top_level = "execution_state_expired_by_ttl"
    else:
        top_level = (
            ";".join(top_reasons)
            if top_reasons
            else "execution_id_expired_or_unknown"
        )

    return JobHandleReadResponse(
        handle=handle,
        kind=kind,
        state="unknown",
        status=None,
        source=_composite_source(rows),
        as_of=_handler_as_of(),
        reason=top_level,
        sources_consulted=sources_list,
    )


async def read_pipeline_async_handle(
    handle: str,
    proxy: StargateProxy | None,
) -> JobHandleReadResponse:
    """Collect tracker, journal, CDP, and bus observations then merge."""
    if not _local_ready(proxy) or proxy is None:
        return merge_execution_observations(
            handle,
            [observe_pipeline_not_ready()],
            single_row_path=True,
        )
    tracker = _get_tracker(proxy)
    if tracker is None:
        return merge_execution_observations(
            handle,
            [observe_pipeline_not_ready()],
            single_row_path=True,
        )
    event_bus = getattr(proxy, "event_bus", None)
    observations: list[_Observation] = []
    observations.append(await observe_tracker(handle, tracker))
    observations.append(
        await observe_journal(handle, event_bus=event_bus),
    )
    observations.extend(await observe_cdp(handle))
    observations.append(await observe_bus(handle, tracker))
    return merge_execution_observations(handle, observations)
