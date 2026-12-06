"""Offline tests for opt-in warm-followup reattach (no Chrome, no network)."""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from cdp_ask.cse_session_harvest_open import harvest_by_opening_url
from cdp_ask.cse_session_models import HarvestRequest, HarvestResponse
from cdp_ask.execution_store import LANE_HARD_LIMIT, ExecutionStore
from cdp_ask.followup import execute_followup
from cdp_ask.followup_reattach import ReattachOutcome, ensure_cse_attached
from cdp_ask.models import FollowupProjectAskRequest

pytestmark = pytest.mark.offline

CSE_A = "https://claude.ai/cowork/cse_abc123"
CSE_PRIOR_38282 = "https://claude.ai/cowork/cse_prior38282"
CSE_TARGET_38282 = "https://claude.ai/cowork/cse_target38282"
CSE_K44_SUCC = "https://claude.ai/cowork/cse_k44_successor"
CSE_OTHER = "https://claude.ai/cowork/cse_otherseat"
K44_LANE = "12286"


@dataclass(frozen=True)
class _FakeReg:
    registration_id: str
    port: int
    profile_suffix: str
    profile: Path
    cdp_url: str
    holder: str
    purpose: str | None = None


def _reg(
    reg_id: str,
    *,
    purpose: str = "operator-proxy",
    cdp: str = "http://127.0.0.1:9223",
) -> _FakeReg:
    return _FakeReg(
        registration_id=reg_id,
        port=9223,
        profile_suffix="s",
        profile=Path("/tmp/p"),
        cdp_url=cdp,
        holder="holder-a",
        purpose=purpose,
    )


class _FakePage:
    def __init__(self, *, bad: bool = False) -> None:
        self.url = ""
        self.bad = bad
        self.closed = False

    async def goto(self, url: str, **_: Any) -> None:
        if self.bad:
            self.url = "https://claude.ai/new"
        else:
            self.url = url

    async def close(self) -> None:
        self.closed = True


class _FakeCtx:
    def __init__(self, *, bad: bool = False) -> None:
        self.bad = bad
        self.pages: list[_FakePage] = []

    async def new_page(self) -> _FakePage:
        page = _FakePage(bad=self.bad)
        self.pages.append(page)
        return page


class _FakePw:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture(autouse=True)
def _mock_bind_unless_isolated_registry(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.node.get_closest_marker("no_bind_mock"):
        return
    if "isolated_registry" in request.fixturenames:
        return
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        MagicMock(return_value=True),
    )


@pytest.fixture
def isolated_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from claude_bundles import cdp_registry as reg

    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    monkeypatch.setattr(reg._store, "REGISTRY_DIR", root)
    monkeypatch.setattr(reg._store, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(reg._store, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(reg._store, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(reg._store, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "REGISTRY_DIR", root)
    monkeypatch.setattr(reg, "REGISTRY_LOG", root / "registry.jsonl")
    monkeypatch.setattr(reg, "ACTIVE_JSON", root / "active.json")
    monkeypatch.setattr(reg, "PORTS_LOCK", root / "ports.lock")
    monkeypatch.setattr(reg, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "_HELD_LOCKS", {})
    monkeypatch.setattr(reg, "PORT_RANGE", range(9223, 9230))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    monkeypatch.setattr(reg.cdp_lane, "is_listening", lambda _port: False)
    monkeypatch.setenv("CDP_REGISTRY_SEAT_AUTHORITY", "1")
    monkeypatch.setattr(
        "claude_bundles.x_display_capacity.probe_x_display",
        lambda **_kwargs: {"x_exhausted": False},
    )
    return root


def _noop_launch(port: int, profile: Path) -> int:
    profile.mkdir(parents=True, exist_ok=True)
    return 1


def _registry_events(
    root: Path, *, event: str, registration_id: str | None = None
) -> list[dict[str, Any]]:
    path = root / "registry.jsonl"
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("event") != event:
            continue
        rid = str(record.get("registration_id") or "")
        if registration_id and rid != registration_id:
            continue
        out.append(record)
    return out


def _borrow_seat_mismatch_setup(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bind_prior: bool,
) -> tuple[Any, str, str, ExecutionStore]:
    """Shared 38282 flow: isolated registry, seat gate, mocked CDP navigation."""
    from claude_bundles import cdp_registry as reg

    store = ExecutionStore()
    lane = "15364"
    reg_holder_id = "reg-lane-holder-38282"
    reg_borrowed = reg.register_lane(
        holder="holder-borrow",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    if bind_prior:
        assert reg.bind_session_address(
            reg_borrowed.registration_id, chat_url=CSE_PRIOR_38282
        )

    async def _snap() -> dict[str, Any]:
        return {
            "seat_rows": [
                {
                    "registration_id": reg_holder_id,
                    "parent_thread": lane,
                    "purpose": "operator-proxy",
                    "seat_bound_at": 1.0,
                }
            ],
            "rows": [],
            "observed_at": "t",
        }

    monkeypatch.setattr(store, "active_work_snapshot", _snap)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.find_page_on_lane", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())
    return reg, reg_borrowed, reg_holder_id, store


def _arm_reattach_mint_lane(monkeypatch: pytest.MonkeyPatch, reg: Any) -> Any:
    """Pre-register mint fallback — reattach must not launch Chrome under pytest."""
    minted = reg.register_lane(
        holder="mint-reattach-fallback",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane",
        lambda **_kwargs: minted,
    )
    return minted


def _connect_factory(*, fail: bool = False, bad_url: bool = False):
    async def _connect(_cdp_url: str) -> tuple[Any, Any, _FakeCtx, Any]:
        if fail:
            raise RuntimeError("connect failed")
        ctx = _FakeCtx(bad=bad_url)
        return _FakePw(), MagicMock(), ctx, MagicMock()

    return _connect


def _patch_list_active(
    monkeypatch: pytest.MonkeyPatch,
    *,
    reg: _FakeReg | None = None,
    reattach_empty: bool = False,
) -> None:
    """Patch shared registry ``list_active`` without clobbering resolve vs reattach."""
    if reg is not None:
        monkeypatch.setattr(
            "cdp_ask.followup_resolve.cdp_registry.chat_url_for_registration",
            lambda rid, _reg=reg: CSE_A if rid == _reg.registration_id else None,
        )
        monkeypatch.setattr(
            "cdp_ask.followup_dormant.cdp_registry.chat_url_for_registration",
            lambda rid, _reg=reg: CSE_A if rid == _reg.registration_id else None,
        )
        monkeypatch.setattr(
            "claude_bundles.cdp_registry.chat_url_for_registration",
            lambda rid, _reg=reg: CSE_A if rid == _reg.registration_id else None,
        )
        monkeypatch.setattr(
            "cdp_ask.followup_reattach.cdp_registry.chat_url_for_registration",
            lambda rid, _reg=reg: CSE_A if rid == _reg.registration_id else None,
        )

    if reg is None:
        monkeypatch.setattr("claude_bundles.cdp_registry.list_active", lambda: [])
        monkeypatch.setattr(
            "cdp_ask.followup_dormant.cdp_registry.list_active", lambda: []
        )
        return

    def _list_active() -> list[_FakeReg]:
        if reattach_empty and inspect.stack()[1].function == "ensure_cse_attached":
            # 4dc48cd7e6 matches chat_url on the attachment journal, so a
            # fixed list_active call index no longer falls on the mint probe.
            return []
        return [reg]

    monkeypatch.setattr("claude_bundles.cdp_registry.list_active", _list_active)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.list_active", _list_active
    )
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.cdp_registry.list_active", _list_active
    )
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.list_active", _list_active
    )


@pytest.mark.asyncio
async def test_unbound_chat_url_miss_echoes_url_and_skipped_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named URL with no bound/dormant seat is an honest miss, not session-gone."""
    store = ExecutionStore()
    ensure = AsyncMock()
    monkeypatch.setattr("cdp_ask.followup.ensure_cse_attached", ensure)
    other = _reg("reg-other")
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.cdp_registry.list_active", lambda: [other]
    )
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.list_active", lambda: [other]
    )
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.cdp_registry.chat_url_for_registration",
        lambda _rid: "https://claude.ai/cowork/cse_other",
    )
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.chat_url_for_registration",
        lambda _rid: "https://claude.ai/cowork/cse_other",
    )
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x"),
        store,
    )
    assert resp.ok is False
    assert resp.error == "cse_not_found_on_lane"
    assert resp.url == CSE_A
    assert resp.reattach_skipped_reason == "no_bound_or_dormant_seat"
    assert resp.reattach_used is False
    ensure.assert_not_called()


@pytest.mark.asyncio
async def test_bound_seat_auto_resumes_without_reattach_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unique active bind + tab not in scan resumes that host; no mint."""
    store = ExecutionStore()
    reg = _reg("reg-1")
    _patch_list_active(monkeypatch, reg=reg)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        MagicMock(),
    )
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x"),
        store,
    )
    assert resp.ok is True
    assert resp.reattach_used is True
    assert resp.lane_created is False


@pytest.mark.asyncio
async def test_paste_retired_url_does_not_call_associate_cse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Followup paste into a chat URL does not write the bus CSE pointer.

    The hop successor is the current association. Breaks when the paste path
    starts calling associate_cse for the URL it pasted into.
    """
    store = ExecutionStore()
    reg = _reg("reg-retired")
    _patch_list_active(monkeypatch, reg=reg)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        MagicMock(),
    )
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    associate = MagicMock()
    monkeypatch.setattr("agent_bus_store.db.cse_associations.associate_cse", associate)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            parent_thread="12286",
        ),
        store,
    )
    assert resp.ok is True
    associate.assert_not_called()


@pytest.mark.asyncio
async def test_reattach_true_without_chat_url() -> None:
    store = ExecutionStore()
    resp = await execute_followup(
        FollowupProjectAskRequest(reattach=True, prompt_text="x", registration_id="r1"),
        store,
    )
    assert resp.ok is False
    assert resp.error == "reattach_requires_chat_url"


@pytest.mark.asyncio
async def test_ensure_cse_attached_reuses_existing_tab_without_navigate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator-reopened CSE tab on a live host must not mint or open a new page."""
    reg = _reg("reg-1")
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.list_active",
        lambda: [reg],
    )
    bind = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        bind,
    )
    navigate = AsyncMock()
    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", navigate)

    async def _connect(_cdp_url: str) -> tuple[Any, Any, _FakeCtx, Any]:
        ctx = _FakeCtx()
        page = _FakePage()
        page.url = CSE_A
        ctx.pages.append(page)
        return _FakePw(), MagicMock(), ctx, MagicMock()

    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect)

    outcome = await ensure_cse_attached(CSE_A, holder="h", purpose="operator-proxy")
    assert outcome.ok is True
    assert outcome.lane_created is False
    assert outcome.registration_id == "reg-1"
    navigate.assert_not_awaited()
    bind.assert_called_once_with("reg-1", chat_url=CSE_A)


@pytest.mark.asyncio
async def test_reuse_path_lane_created_false(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = _reg("reg-1")
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.list_active",
        lambda: [reg],
    )
    register = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h", purpose="operator-proxy")
    assert outcome.ok is True
    assert outcome.lane_created is False
    register.assert_not_called()


@pytest.mark.asyncio
async def test_restricted_resume_does_not_navigate_other_cse_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto-resume must not goto a host that already holds a different CSE."""
    bound = _reg("reg-bound")
    other = _reg("reg-other", cdp="http://127.0.0.1:9224")
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.list_active",
        lambda: [other, bound],
    )
    navigated: list[str] = []

    async def _nav(lane: _FakeReg, _chat_url: str) -> tuple[Any, Any]:
        navigated.append(lane.registration_id)
        page = _FakePage()
        page.url = CSE_A
        return page, _FakePw()

    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", _nav)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        MagicMock(),
    )

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        allow_mint=False,
        restrict_to_registration_id="reg-bound",
    )
    assert outcome.ok is True
    assert navigated == ["reg-bound"]
    assert outcome.registration_id == "reg-bound"


def _skip_dormant_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.dormant_for_chat_url",
        lambda _url: None,
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach._wake_dormant_seat",
        AsyncMock(return_value=None),
    )


def _two_lane_nav_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_FakeReg, _FakeReg]:
    first = _reg("reg-first", cdp="http://127.0.0.1:9223")
    second = _reg("reg-second", cdp="http://127.0.0.1:9224")
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.list_active",
        lambda: [first, second],
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.find_page_on_lane",
        AsyncMock(return_value=None),
    )

    async def _nav(lane: _FakeReg, _chat_url: str) -> tuple[Any, Any]:
        page = _FakePage()
        page.url = _chat_url
        return page, _FakePw()

    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", _nav)
    return first, second


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_reattach_tries_next_lane_after_bind_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First candidate bind refusal must not block a later lane."""
    _skip_dormant_wake(monkeypatch)
    first, second = _two_lane_nav_setup(monkeypatch)

    def _bind(rid: str, *, chat_url: str) -> bool:
        return rid == second.registration_id

    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        _bind,
    )
    register = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h", purpose="operator-proxy")
    assert outcome.ok is True
    assert outcome.registration_id == second.registration_id
    assert outcome.attempted_registration_ids == (first.registration_id,)
    register.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_reattach_mints_after_all_lane_binds_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_dormant_wake(monkeypatch)
    _two_lane_nav_setup(monkeypatch)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        lambda _rid, **_: False,
    )
    minted = _reg("reg-minted")
    register = MagicMock(return_value=minted)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )

    def _bind_mint_only(rid: str, *, chat_url: str) -> bool:
        return rid == minted.registration_id

    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        _bind_mint_only,
    )

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        purpose="operator-proxy",
        parent_thread="22938",
        allow_mint=True,
    )
    assert outcome.ok is True
    assert outcome.lane_created is True
    assert outcome.registration_id == minted.registration_id
    register.assert_called_once_with(
        holder="h",
        purpose="operator-proxy",
        parent_thread="22938",
        mission_kind=None,
        job=None,
    )


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_reattach_mint_bind_refusal_deregisters_and_lists_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_dormant_wake(monkeypatch)
    first, second = _two_lane_nav_setup(monkeypatch)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        lambda _rid, **_: False,
    )
    minted = _reg("reg-minted")
    register = MagicMock(return_value=minted)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )
    deregister = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.deregister_lane", deregister
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h", allow_mint=True)
    assert outcome.ok is False
    assert outcome.error == "attachment.refused"
    assert outcome.registration_id == minted.registration_id
    assert outcome.attempted_registration_ids == (
        first.registration_id,
        second.registration_id,
        minted.registration_id,
    )
    deregister.assert_called_once_with(minted.registration_id)


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_reattach_skips_lane_holding_other_chat_url_mints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must not CDP-touch a host registered to another seat's CSE URL."""
    _skip_dormant_wake(monkeypatch)
    other_bound = _reg("reg-other-chat")
    unbound = _reg("reg-unbound", cdp="http://127.0.0.1:9224")
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.list_active",
        lambda: [other_bound, unbound],
    )

    def _url_for(rid: str) -> str | None:
        if rid == other_bound.registration_id:
            return CSE_OTHER
        return None

    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.chat_url_for_registration",
        _url_for,
    )
    find_calls: list[str] = []
    nav_calls: list[str] = []

    async def _find(cdp_url: str, _chat_url: str) -> None:
        if cdp_url == other_bound.cdp_url:
            find_calls.append(other_bound.registration_id)
        return None

    async def _nav(lane: _FakeReg, _chat_url: str) -> tuple[Any, Any]:
        nav_calls.append(lane.registration_id)
        page = _FakePage()
        page.url = _chat_url
        return page, _FakePw()

    monkeypatch.setattr("cdp_ask.followup_reattach.find_page_on_lane", _find)
    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", _nav)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        lambda _rid, **_: False,
    )
    minted = _reg("reg-minted")
    register = MagicMock(return_value=minted)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )

    def _bind_mint_only(rid: str, *, chat_url: str) -> bool:
        return rid == minted.registration_id

    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        _bind_mint_only,
    )

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        parent_thread="22938",
        allow_mint=True,
    )
    assert other_bound.registration_id not in find_calls
    assert other_bound.registration_id not in nav_calls
    assert unbound.registration_id in nav_calls
    assert outcome.ok is True
    assert outcome.registration_id == minted.registration_id
    register.assert_called_once_with(
        holder="h",
        purpose=None,
        parent_thread="22938",
        mission_kind=None,
        job=None,
    )


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_reattach_same_bound_chat_url_lane_still_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_dormant_wake(monkeypatch)
    bound = _reg("reg-bound-same")
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.list_active",
        lambda: [bound],
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.chat_url_for_registration",
        lambda rid: CSE_A if rid == bound.registration_id else None,
    )
    find_calls: list[str] = []

    async def _find(cdp_url: str, _chat_url: str) -> tuple[Any, Any]:
        find_calls.append(cdp_url)
        page = _FakePage()
        page.url = CSE_A
        return page, _FakePw()

    nav = AsyncMock()
    monkeypatch.setattr("cdp_ask.followup_reattach.find_page_on_lane", _find)
    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", nav)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        lambda _rid, **_: True,
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h", allow_mint=False)
    assert outcome.ok is True
    assert find_calls == [bound.cdp_url]
    nav.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_reattach_unbound_lane_still_navigated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_dormant_wake(monkeypatch)
    unbound = _reg("reg-unbound-only")
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.list_active",
        lambda: [unbound],
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.chat_url_for_registration",
        lambda _rid: None,
    )
    find = AsyncMock(return_value=None)
    nav_calls: list[str] = []

    async def _nav(lane: _FakeReg, _chat_url: str) -> tuple[Any, Any]:
        nav_calls.append(lane.registration_id)
        page = _FakePage()
        page.url = _chat_url
        return page, _FakePw()

    monkeypatch.setattr("cdp_ask.followup_reattach.find_page_on_lane", find)
    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", _nav)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        lambda _rid, **_: True,
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h", allow_mint=False)
    assert outcome.ok is True
    assert nav_calls == [unbound.registration_id]
    find.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_reattach_all_lane_refusals_no_mint_returns_last_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _skip_dormant_wake(monkeypatch)
    first, second = _two_lane_nav_setup(monkeypatch)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only",
        lambda _rid, **_: False,
    )
    register = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        allow_mint=False,
    )
    assert outcome.ok is False
    assert outcome.error == "reattach_no_host_available"
    assert outcome.registration_id == second.registration_id
    assert outcome.attempted_registration_ids == (
        first.registration_id,
        second.registration_id,
    )
    assert outcome.detail is not None
    assert "attachment.refused" in outcome.detail
    register.assert_not_called()


@pytest.mark.asyncio
async def test_launch_path_registers_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("claude_bundles.cdp_registry.list_active", lambda: [])
    fake_reg = _reg("reg-new")
    register = MagicMock(return_value=fake_reg)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")
    assert outcome.ok is True
    assert outcome.lane_created is True
    register.assert_called_once_with(
        holder="h", purpose=None, parent_thread=None, mission_kind=None, job=None
    )


@pytest.mark.asyncio
@pytest.mark.no_bind_mock
async def test_operator_mint_with_lane_yields_seat_open_after_bind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mint binds chat_url only; the driving seat is the post-acquire commit."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import seat_open

    root = tmp_path / "cdp-registry"
    root.mkdir()
    regs = root / "registrations"
    regs.mkdir()
    for target in (reg._store, reg):
        monkeypatch.setattr(target, "REGISTRY_DIR", root)
        monkeypatch.setattr(target, "REGISTRY_LOG", root / "registry.jsonl")
        monkeypatch.setattr(target, "ACTIVE_JSON", root / "active.json")
        monkeypatch.setattr(target, "PORTS_LOCK", root / "ports.lock")
        monkeypatch.setattr(target, "REGISTRATIONS_DIR", regs)
    monkeypatch.setattr(reg, "_HELD_LOCKS", {})
    monkeypatch.setattr(reg, "PORT_RANGE", range(9223, 9226))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    monkeypatch.setattr(
        reg.cdp_lane,
        "_launch_chrome",
        lambda port, profile: profile.mkdir(parents=True, exist_ok=True) or 1,
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )

    from services.git_integration_worker.cse_session_holders import RemoteUpsert

    monkeypatch.setattr(
        "services.git_integration_worker.cse_session_holders.upsert_holder_remote",
        lambda **_kwargs: RemoteUpsert.OK,
    )
    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        purpose="operator-proxy",
        parent_thread="10479",
    )
    assert outcome.ok is True
    assert outcome.lane_created is True
    row = reg._load_active()[outcome.registration_id]
    assert not seat_open(row, "10479")
    from claude_bundles.cdp_registry.session_address import commit_reattach_driving_seat

    status = commit_reattach_driving_seat(
        outcome.registration_id or "",
        chat_url=CSE_A,
        lane="10479",
        snapshot_holder_id=outcome.seat_snapshot_holder_id,
        snapshot_seat_bound_at=outcome.seat_snapshot_bound_at,
    )
    assert status == "committed"
    row = reg._load_active()[outcome.registration_id]
    assert seat_open(row, "10479")


@pytest.mark.asyncio
async def test_at_hard_limit_still_mints_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes = [_reg(f"reg-{i}") for i in range(LANE_HARD_LIMIT)]
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.list_active",
        lambda: lanes,
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.count_capacity_lanes",
        lambda: LANE_HARD_LIMIT,
    )
    fake_reg = _reg("reg-new")
    register = MagicMock(return_value=fake_reg)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")
    assert outcome.ok is True
    assert outcome.error != "lane_capacity_exhausted"


@pytest.mark.asyncio
async def test_orphan_only_discovery_does_not_exhaust_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes = [_reg(f"orphan-{i}") for i in range(LANE_HARD_LIMIT)]
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.list_active",
        lambda: lanes,
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.count_capacity_lanes",
        lambda: 0,
    )
    fake_reg = _reg("reg-new")
    register = MagicMock(return_value=fake_reg)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.deregister_lane", MagicMock()
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(fail=True),
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")
    assert outcome.error != "lane_capacity_exhausted"
    assert outcome.error == "reattach_navigate_failed"
    register.assert_called_once_with(
        holder="h", purpose=None, parent_thread=None, mission_kind=None, job=None
    )


@pytest.mark.asyncio
async def test_verify_failure_teardown_and_no_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecutionStore()
    reg = _reg("reg-new")
    _patch_list_active(monkeypatch, reg=reg, reattach_empty=True)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(return_value=[]),
    )
    deregister = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane",
        MagicMock(return_value=reg),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.deregister_lane",
        deregister,
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(bad_url=True),
    )
    paste = AsyncMock()
    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x", reattach=True),
        store,
    )
    assert resp.ok is False
    assert resp.error == "reattach_navigate_failed"
    paste.assert_not_called()
    deregister.assert_called_once_with("reg-new")


@pytest.mark.asyncio
async def test_created_lane_deregistered_when_not_retained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecutionStore()
    reg = _reg("reg-new")
    _patch_list_active(monkeypatch, reg=reg, reattach_empty=True)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane",
        MagicMock(return_value=reg),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )
    deregister = MagicMock()
    monkeypatch.setattr("cdp_ask.followup.cdp_registry.deregister_lane", deregister)
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(page, pw)),
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x", reattach=True),
        store,
    )
    assert resp.ok is True
    assert resp.lane_created is True
    assert resp.reattach_used is True
    deregister.assert_called_once_with("reg-new")


@pytest.mark.asyncio
async def test_created_lane_retained_when_retain_lane_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecutionStore()
    reg = _reg("reg-new")
    _patch_list_active(monkeypatch, reg=reg, reattach_empty=True)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane",
        MagicMock(return_value=reg),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )
    deregister = MagicMock()
    monkeypatch.setattr("cdp_ask.followup.cdp_registry.deregister_lane", deregister)
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(page, pw)),
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            reattach=True,
            retain_lane=True,
        ),
        store,
    )
    assert resp.ok is True
    deregister.assert_not_called()


@pytest.mark.asyncio
async def test_reused_lane_never_deregistered(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ExecutionStore()
    reg = _reg("reg-1")
    _patch_list_active(monkeypatch, reg=reg)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )
    deregister = MagicMock()
    monkeypatch.setattr("cdp_ask.followup.cdp_registry.deregister_lane", deregister)
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(page, pw)),
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x", reattach=True),
        store,
    )
    assert resp.ok is True
    assert resp.lane_created is False
    deregister.assert_not_called()


@pytest.mark.asyncio
async def test_unbound_binding_caps_human_visible_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5: unbound + send_verified cannot satisfy human_visible gate."""
    from cdp_ask.followup_receipts import paste_response

    req = FollowupProjectAskRequest(prompt_text="x", min_receipt="human_visible")
    resp = paste_response(
        req=req,
        target_registration_id="reg-1",
        url=CSE_A,
        pasted_at=1.0,
        streaming=False,
        receipt="dom_paste",
        lane_created=False,
        reattach_used=False,
        target_binding="unbound",
    )
    assert resp.target_binding == "unbound"
    assert resp.send_verified is True
    assert resp.ok is False
    assert resp.error == "send_unverified"


@pytest.mark.asyncio
async def test_human_visible_fails_before_lane_mint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecutionStore()
    register = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )
    monkeypatch.setattr("cdp_ask.followup.ensure_cse_attached", AsyncMock())
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            min_receipt="human_visible",
        ),
        store,
    )
    assert resp.ok is False
    assert resp.error == "human_visible_receipt_unavailable"
    assert resp.receipt is None
    register.assert_not_called()


@pytest.mark.asyncio
async def test_wake_not_emitted_when_lane_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecutionStore()
    reg = _reg("reg-new")
    _patch_list_active(monkeypatch, reg=reg, reattach_empty=True)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane",
        MagicMock(return_value=reg),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp",
        _connect_factory(),
    )
    monkeypatch.setattr("cdp_ask.followup.cdp_registry.deregister_lane", MagicMock())
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(page, pw)),
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_committed",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    wake = MagicMock()
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.emit_wake_delivered_transition",
        wake,
    )
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.resolve_wake_obligation_for_receipt",
        MagicMock(return_value=("thread-1", "obl-1")),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            reattach=True,
            min_receipt="dom_committed",
        ),
        store,
    )
    assert resp.ok is True
    assert resp.lane_created is True
    assert resp.receipt == "dom_committed"
    wake.assert_not_called()


@pytest.mark.asyncio
async def test_retain_lane_keeps_page_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecutionStore()
    reg = _reg("reg-new")
    _patch_list_active(monkeypatch, reg=reg, reattach_empty=True)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    fake_page = _FakePage()
    fake_page.url = CSE_A
    fake_pw = _FakePw()

    async def _navigate(_lane: Any, _url: str) -> tuple[Any, Any]:
        return fake_page, fake_pw

    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane",
        MagicMock(return_value=reg),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach._navigate_new_page",
        _navigate,
    )
    deregister = MagicMock()
    monkeypatch.setattr("cdp_ask.followup.cdp_registry.deregister_lane", deregister)
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(MagicMock(url=CSE_A), AsyncMock())),
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            reattach=True,
            retain_lane=True,
        ),
        store,
    )
    assert resp.ok is True
    deregister.assert_not_called()
    assert fake_page.closed is False
    assert fake_pw.stopped is True


@pytest.mark.asyncio
async def test_dom_committed_gate_fails_when_only_dom_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ExecutionStore()
    reg = _reg("reg-1")
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.list_active",
        lambda: [reg],
    )
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(return_value=[CSE_A]),
    )
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(page, pw)),
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            min_receipt="dom_committed",
        ),
        store,
    )
    assert resp.ok is False
    assert resp.receipt == "dom_paste"
    assert resp.send_verified is True
    assert resp.error == "send_unverified"


@pytest.fixture(autouse=True)
def _no_dormant_seats(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default every test to an empty dormant set; wake tests opt back in.

    Without this the reattach path would consult the operator's real registry and
    could relaunch a live seat during an offline test.
    """
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.dormant_for_chat_url", lambda _url: None
    )
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.dormant_for_chat_url",
        lambda _url: None,
    )


@dataclass(frozen=True)
class _FakeSeat:
    registration_id: str
    chat_url: str
    profile_suffix: str = "s"
    purpose: str = "operator-proxy"
    dormant_at: float = 10.0


def _patch_dormant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    seat: _FakeSeat | None,
    relaunch: Any = None,
) -> None:
    for target in (
        "claude_bundles.cdp_registry.dormant_for_chat_url",
        "cdp_ask.followup_reattach.cdp_registry.dormant_for_chat_url",
        "cdp_ask.followup_dormant.cdp_registry.dormant_for_chat_url",
    ):
        monkeypatch.setattr(target, lambda _url, _s=seat: _s)
    if relaunch is not None:
        monkeypatch.setattr(
            "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
        )


@pytest.mark.asyncio
async def test_dormant_seat_is_woken_before_borrowing_another_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seat that owns the session resumes it; other glass is not borrowed."""
    other = _reg("reg-live", cdp="http://127.0.0.1:9224")
    monkeypatch.setattr("claude_bundles.cdp_registry.list_active", lambda: [other])
    woken = _reg("reg-parked")
    relaunch = MagicMock(return_value=woken)
    _patch_dormant(monkeypatch, seat=_FakeSeat("reg-parked", CSE_A), relaunch=relaunch)
    register = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.register_lane", register
    )
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())

    outcome = await ensure_cse_attached(CSE_A, holder="h", purpose="operator-proxy")

    assert outcome.ok is True
    assert outcome.relaunched is True
    assert outcome.lane_created is False
    assert outcome.registration_id == "reg-parked"
    relaunch.assert_called_once_with("reg-parked", holder="h", job=None)
    register.assert_not_called()


@pytest.mark.asyncio
async def test_dormant_relaunch_failure_is_reported_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("claude_bundles.cdp_registry.list_active", lambda: [])
    _patch_dormant(
        monkeypatch,
        seat=_FakeSeat("reg-parked", CSE_A),
        relaunch=MagicMock(side_effect=RuntimeError("no port")),
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")

    assert outcome.ok is False
    assert outcome.error == "dormant_relaunch_failed"


def _seed_k44_superseded_dormant_predecessor(
    *,
    successor_live: bool = True,
) -> tuple[str, str]:
    """Predecessor dormant+closed; successor holds open seat on K44_LANE."""
    from claude_bundles import cdp_registry as reg

    pred = reg.register_lane(
        holder="pred-chrome",
        purpose="operator-proxy",
        mission_kind="hop",
        parent_thread=K44_LANE,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_chat_url_only(pred.registration_id, chat_url=CSE_A)
    reg.bind_driving_seat(pred.registration_id)
    succ = reg.register_lane(
        holder="succ-chrome",
        purpose="operator-proxy",
        mission_kind="hop",
        parent_thread=K44_LANE,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_chat_url_only(succ.registration_id, chat_url=CSE_K44_SUCC)
    reg.bind_driving_seat(succ.registration_id)
    assert reg.make_dormant(pred.registration_id, reason="idle_exit") is not None
    if not successor_live:
        active = reg._store.load_active()
        active[succ.registration_id]["status"] = "dormant"
        active[succ.registration_id]["seat_closed_at"] = 1.0
        reg._store.write_active(active)
    return pred.registration_id, succ.registration_id


def _restore_dormant_for_chat_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from claude_bundles.cdp_registry.dormant import dormant_for_chat_url

    for target in (
        "claude_bundles.cdp_registry.dormant_for_chat_url",
        "cdp_ask.followup_dormant.cdp_registry.dormant_for_chat_url",
        "cdp_ask.followup_reattach.cdp_registry.dormant_for_chat_url",
    ):
        monkeypatch.setattr(target, dormant_for_chat_url)


def _k44_attach_patches(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    relaunch = MagicMock()
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.find_page_on_lane", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.tab_rows.inflight_row_for_chat_url",
        lambda _url: None,
    )
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())
    return relaunch


def _assert_k44_successor_row_unchanged(succ_id: str) -> None:
    snap = _succ_row_snapshot(succ_id)
    assert snap["chat_url"] == CSE_K44_SUCC
    assert snap["holder"] == "succ-chrome"
    assert snap["seat_lane"] == K44_LANE
    assert snap.get("seat_bound_at") is not None
    assert snap.get("seat_closed_at") is None


@pytest.mark.asyncio
async def test_k44_superseded_dormant_attach_page_only_on_successor(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1: page-only on successor; successor chat_url row unchanged."""
    from claude_bundles import cdp_registry as reg

    pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = _k44_attach_patches(monkeypatch)
    bind = MagicMock(wraps=reg.bind_chat_url_only)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only", bind
    )

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="followup-test",
        purpose="operator-proxy",
        parent_thread=K44_LANE,
        restrict_to_registration_id=succ_id,
        allow_k44_superseded_page_only=True,
    )

    assert outcome.ok is True
    assert outcome.registration_id == succ_id
    assert outcome.page_only_borrow is True
    assert outcome.reattach_bound_chat_url is None
    relaunch.assert_not_called()
    assert not any(
        args[0] == succ_id and args[1].get("chat_url") == CSE_A
        for args, _ in bind.call_args_list
    )
    _assert_k44_successor_row_unchanged(succ_id)
    del pred_id, isolated_registry


@pytest.mark.no_bind_mock
@pytest.mark.asyncio
async def test_k44_execute_followup_stored_successor_chat_does_not_identity_mismatch(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second resolve after reattach must not treat internal reg rewrite as caller mismatch."""
    _pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    _k44_attach_patches(monkeypatch)
    store = ExecutionStore()

    async def _snap() -> dict[str, Any]:
        return {
            "seat_rows": [
                {
                    "registration_id": succ_id,
                    "parent_thread": K44_LANE,
                    "purpose": "operator-proxy",
                    "seat_bound_at": 1.0,
                }
            ],
            "rows": [],
            "observed_at": "t",
        }

    monkeypatch.setattr(store, "active_work_snapshot", _snap)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    paste = AsyncMock(
        return_value={
            "send_verified": True,
            "receipt": "dom_paste",
            "streaming_at_paste": False,
            "url": CSE_A,
            "pasted_at": 1.0,
        }
    )
    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    paste_page = _FakePage()
    paste_page.url = CSE_A
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(paste_page, _FakePw())),
    )

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="k44 stored successor chat",
            parent_thread=K44_LANE,
        ),
        store,
    )

    assert resp.ok is True, f"error={resp.error!r} detail={resp.detail!r}"
    assert resp.error != "identity_mismatch"
    paste.assert_awaited_once()
    del _pred_id, isolated_registry


@pytest.mark.no_bind_mock
@pytest.mark.asyncio
async def test_k44_followup_reattach_paste_preserves_successor_seat_row(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1+5: reattach runs; paste to pred URL; successor row unchanged."""
    pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = _k44_attach_patches(monkeypatch)
    store = ExecutionStore()
    reattach_attempts: list[str] = []

    async def _snap() -> dict[str, Any]:
        return {
            "seat_rows": [
                {
                    "registration_id": succ_id,
                    "parent_thread": K44_LANE,
                    "purpose": "operator-proxy",
                    "seat_bound_at": 1.0,
                }
            ],
            "rows": [],
            "observed_at": "t",
        }

    monkeypatch.setattr(store, "active_work_snapshot", _snap)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )

    real_ensure = ensure_cse_attached

    async def _ensure_with_mark(*args: Any, **kwargs: Any) -> ReattachOutcome:
        reattach_attempts.append("called")
        return await real_ensure(*args, **kwargs)

    monkeypatch.setattr("cdp_ask.followup.ensure_cse_attached", _ensure_with_mark)
    paste = AsyncMock(
        return_value={
            "send_verified": True,
            "receipt": "dom_paste",
            "streaming_at_paste": False,
            "url": CSE_A,
            "pasted_at": 1.0,
        }
    )
    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    paste_page = _FakePage()
    paste_page.url = CSE_A
    paste_pw = _FakePw()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(return_value=(paste_page, paste_pw)),
    )

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="k44 walk-back",
            parent_thread=K44_LANE,
        ),
        store,
    )

    assert resp.ok is True, f"error={resp.error!r} detail={resp.detail!r}"
    assert reattach_attempts == ["called"]
    relaunch.assert_not_called()
    paste.assert_awaited_once()
    assert paste_page.url == CSE_A
    _assert_k44_successor_row_unchanged(succ_id)
    del pred_id, isolated_registry


@pytest.mark.no_bind_mock
@pytest.mark.asyncio
async def test_k44_parent_thread_followup_resolves_successor_after_predecessor_paste(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 2: K44 paste to pred URL, then lane-only followup hits successor."""
    from claude_bundles import cdp_registry as reg

    _pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    _k44_attach_patches(monkeypatch)
    store = ExecutionStore()

    async def _snap() -> dict[str, Any]:
        return {
            "seat_rows": [
                {
                    "registration_id": succ_id,
                    "parent_thread": K44_LANE,
                    "purpose": "operator-proxy",
                    "seat_bound_at": 1.0,
                }
            ],
            "rows": [],
            "observed_at": "t",
        }

    monkeypatch.setattr(store, "active_work_snapshot", _snap)
    lane_body = {
        "state": "current",
        "basis": "seat_holder",
        "seat_holder": {
            "registration_id": succ_id,
            "chat_url": CSE_K44_SUCC,
        },
        "current": {"chat_url": CSE_K44_SUCC},
    }
    monkeypatch.setattr(
        "cdp_ask.lane_current_cse.resolve_lane_current_cse",
        lambda _lane, snap=None: lane_body,
    )
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A], [CSE_K44_SUCC]]),
    )
    paste_page = _FakePage()
    paste_page.url = CSE_A
    succ_page = _FakePage()
    succ_page.url = CSE_K44_SUCC
    paste = AsyncMock(
        side_effect=[
            {
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            },
            {
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_K44_SUCC,
                "pasted_at": 2.0,
            },
        ]
    )
    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    async def _find_page(_cdp: str, url: str) -> tuple[Any, Any]:
        from claude_bundles.cse_url import normalize_cse_url

        if normalize_cse_url(url) == normalize_cse_url(CSE_A):
            return paste_page, _FakePw()
        return succ_page, _FakePw()

    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane",
        AsyncMock(side_effect=_find_page),
    )

    first = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="k44 pred paste",
            parent_thread=K44_LANE,
        ),
        store,
    )
    assert first.ok is True, f"first error={first.error!r} detail={first.detail!r}"
    assert first.url == CSE_A

    second = await execute_followup(
        FollowupProjectAskRequest(prompt_text="lane-only", parent_thread=K44_LANE),
        store,
    )
    assert second.ok is True, f"second error={second.error!r}"
    assert second.url == CSE_K44_SUCC
    assert paste.await_count == 2
    _assert_k44_successor_row_unchanged(succ_id)
    del reg


@pytest.mark.asyncio
async def test_k44_negative_successor_dormant_real_registry(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3: successor not live → dormant_relaunch_failed (real registry)."""
    from claude_bundles.cdp_registry.models import RegistryError

    _seed_k44_superseded_dormant_predecessor(successor_live=False)
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = MagicMock(
        side_effect=RegistryError(
            "registration has seat_closed_at set; "
            "refusing relaunch of a superseded seat"
        )
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.tab_rows.inflight_row_for_chat_url",
        lambda _url: None,
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")

    assert outcome.ok is False
    assert outcome.error == "dormant_relaunch_failed"
    relaunch.assert_called_once()


@pytest.mark.asyncio
async def test_k44_negative_missing_superseded_by_real_registry(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3: no superseded_by → dormant_relaunch_failed."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import RegistryError

    pred_id, _succ_id = _seed_k44_superseded_dormant_predecessor()
    active = reg._store.load_active()
    active[pred_id]["superseded_by"] = None
    reg._store.write_active(active)
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = MagicMock(
        side_effect=RegistryError("seat_closed_at set; refusing relaunch")
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.tab_rows.inflight_row_for_chat_url",
        lambda _url: None,
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")

    assert outcome.error == "dormant_relaunch_failed"
    relaunch.assert_called_once()


@pytest.mark.asyncio
async def test_k44_attach_never_borrows_unrelated_host(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 4: K44 attach uses only the successor host."""
    from claude_bundles import cdp_registry as reg

    pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    other = reg.register_lane(
        holder="other-lane",
        purpose="operator-proxy",
        mission_kind="hop",
        parent_thread="99999",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    relaunch = _k44_attach_patches(monkeypatch)
    from cdp_ask import followup_reattach as fr

    navigate = AsyncMock(wraps=fr._navigate_new_page)
    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", navigate)

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        allow_k44_superseded_page_only=True,
    )

    assert outcome.ok is True
    relaunch.assert_not_called()
    for call in navigate.await_args_list:
        lane = call.args[0]
        assert lane.registration_id == succ_id
    assert other.registration_id != succ_id
    del pred_id


@pytest.mark.asyncio
async def test_k44_harvest_page_only_preserves_successor_row(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1: harvest via page-only; successor chat_url unchanged."""
    _pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = _k44_attach_patches(monkeypatch)
    harvest_page = AsyncMock(
        return_value=HarvestResponse(outcome="harvested", provenance={})
    )
    monkeypatch.setattr(
        "cdp_ask.cse_session_harvest_open._teardown_opened",
        AsyncMock(),
    )
    result = await harvest_by_opening_url(
        CSE_A,
        HarvestRequest(chat_url=CSE_A),
        None,
        harvest_page,
    )
    assert result.outcome == "harvested"
    relaunch.assert_not_called()
    harvest_page.assert_awaited_once()
    _assert_k44_successor_row_unchanged(succ_id)


def _succ_row_snapshot(succ_id: str) -> dict[str, Any]:
    from claude_bundles import cdp_registry as reg

    row = reg._store.load_active()[succ_id]
    return {
        "status": row.get("status"),
        "chat_url": row.get("chat_url"),
        "seat_closed_at": row.get("seat_closed_at"),
        "holder": row.get("holder"),
        "seat_lane": row.get("seat_lane") or row.get("parent_thread"),
        "seat_bound_at": row.get("seat_bound_at"),
    }


@pytest.mark.asyncio
async def test_k44_opt_in_off_skips_page_only_uses_dormant_wake(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default attach must not K44 page-only; superseded wake fails closed."""
    from claude_bundles.cdp_registry.models import RegistryError

    _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = MagicMock(
        side_effect=RegistryError(
            "registration has seat_closed_at set; "
            "refusing relaunch of a superseded seat"
        )
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.tab_rows.inflight_row_for_chat_url",
        lambda _url: None,
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")

    assert outcome.ok is False
    assert outcome.error == "dormant_relaunch_failed"
    assert outcome.page_only_borrow is False
    relaunch.assert_called_once()


@pytest.mark.asyncio
async def test_k44_opt_in_refused_when_successor_seat_not_open(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F4: successor row present but seat closed → no K44 attach or writes."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import RegistryError

    pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    active = reg._store.load_active()
    active[succ_id]["seat_closed_at"] = 99.0
    reg._store.write_active(active)
    before = _succ_row_snapshot(succ_id)
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = MagicMock(
        side_effect=RegistryError("seat_closed_at set; refusing relaunch")
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
    )
    bind = MagicMock(wraps=reg.bind_chat_url_only)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.bind_chat_url_only", bind
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.tab_rows.inflight_row_for_chat_url",
        lambda _url: None,
    )

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        allow_k44_superseded_page_only=True,
    )

    assert outcome.ok is False
    assert outcome.error == "dormant_relaunch_failed"
    bind.assert_not_called()
    assert _succ_row_snapshot(succ_id) == before
    del pred_id


@pytest.mark.asyncio
async def test_k44_opt_in_refused_when_successor_host_not_listable(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F4: successor not host-listable → no K44 attach or writes."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import RegistryError

    pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    active = reg._store.load_active()
    active[succ_id]["status"] = "released"
    reg._store.write_active(active)
    before = _succ_row_snapshot(succ_id)
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = MagicMock(
        side_effect=RegistryError("seat_closed_at set; refusing relaunch")
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
    )
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.tab_rows.inflight_row_for_chat_url",
        lambda _url: None,
    )

    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        allow_k44_superseded_page_only=True,
    )

    assert outcome.ok is False
    assert outcome.error == "dormant_relaunch_failed"
    assert _succ_row_snapshot(succ_id) == before
    del pred_id


@pytest.mark.asyncio
async def test_k44_resume_host_lost_leaves_successor_unchanged(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N1 falsifier: resume on K44 pred row must not touch live successor host."""
    from claude_bundles.cdp_registry.models import RegistryError

    from cdp_ask.execution_resume import resume_execution

    pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    before = _succ_row_snapshot(succ_id)
    _restore_dormant_for_chat_url(monkeypatch)
    _k44_attach_patches(monkeypatch)
    relaunch = MagicMock(
        side_effect=RegistryError(
            "registration has seat_closed_at set; "
            "refusing relaunch of a superseded seat"
        )
    )
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.cdp_registry.relaunch_dormant", relaunch
    )
    dispose = MagicMock()
    monkeypatch.setattr("cdp_ask.execution_resume._dispose_host", dispose)

    store = ExecutionStore()
    record = await store.adopt(
        execution_id="k44-resume-falsifier",
        registration_id=pred_id,
        holder="cdp-ask-satellite",
        purpose="operator-proxy",
        parent_thread=K44_LANE,
        mission_kind=None,
        started_at=1.0,
        durable_state="streaming",
    )

    await resume_execution(store, record, trigger="host_lost")

    assert _succ_row_snapshot(succ_id) == before
    assert record.registration_id == pred_id
    dispose.assert_not_called()
    failed = await store.get("k44-resume-falsifier")
    assert failed is not None
    assert failed.status == "failed"
    assert "dormant_relaunch_failed" in (failed.error or "")


@pytest.mark.asyncio
async def test_resume_refuses_page_only_borrow_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m1 guard 2: resume fails with resume_page_only_refused, not attach success."""
    from cdp_ask.execution_resume import resume_execution
    from cdp_ask.followup_reattach import ReattachOutcome

    store = ExecutionStore()
    record = await store.adopt(
        execution_id="page-only-guard",
        registration_id="pred-reg",
        holder="h",
        purpose="operator-proxy",
        parent_thread=K44_LANE,
        mission_kind=None,
        started_at=1.0,
        durable_state="streaming",
    )
    page = _FakePage()
    page.url = CSE_A

    async def _ensure(*_a: Any, **_k: Any) -> ReattachOutcome:
        return ReattachOutcome(
            ok=True,
            registration_id="succ-reg",
            page=page,
            pw=_FakePw(),
            page_only_borrow=True,
            page_only_close_tab=True,
        )

    monkeypatch.setattr("cdp_ask.followup_reattach.ensure_cse_attached", _ensure)
    monkeypatch.setattr(
        "cdp_ask.execution_resume._row_for",
        lambda _rid: {"chat_url": CSE_A, "status": "active"},
    )
    teardown = AsyncMock()
    monkeypatch.setattr("cdp_ask.cse_session_harvest_open._teardown_opened", teardown)

    await resume_execution(store, record, trigger="host_lost")

    teardown.assert_awaited_once()
    failed = await store.get("page-only-guard")
    assert failed is not None
    assert failed.status == "failed"
    assert "resume_page_only_refused" in (failed.error or "")


@pytest.mark.asyncio
async def test_k44_page_only_teardown_closes_tab_opened_by_navigate(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m4: K44 navigate path sets page_only_close_tab; harvest teardown closes it."""
    from cdp_ask.cse_session_harvest_open import _teardown_opened
    from cdp_ask.followup_reattach import ReattachOutcome

    _pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    relaunch = _k44_attach_patches(monkeypatch)
    page = _FakePage()
    page.url = CSE_A
    outcome = ReattachOutcome(
        ok=True,
        registration_id=succ_id,
        page=page,
        pw=_FakePw(),
        page_only_borrow=True,
        page_only_close_tab=True,
    )
    await _teardown_opened(outcome)
    assert page.closed is True
    relaunch.assert_not_called()


@pytest.mark.asyncio
async def test_k44_page_only_teardown_preserves_preexisting_tab(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m4: K44 find_page reuse must not close the operator's existing tab."""
    from cdp_ask.cse_session_harvest_open import _teardown_opened

    _pred_id, succ_id = _seed_k44_superseded_dormant_predecessor()
    _restore_dormant_for_chat_url(monkeypatch)
    _k44_attach_patches(monkeypatch)
    page = _FakePage()
    page.url = CSE_A
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.find_page_on_lane",
        AsyncMock(return_value=(page, _FakePw())),
    )
    outcome = await ensure_cse_attached(
        CSE_A,
        holder="h",
        allow_k44_superseded_page_only=True,
    )
    assert outcome.ok is True
    assert outcome.page_only_borrow is True
    assert outcome.page_only_close_tab is False
    assert outcome.page is page
    await _teardown_opened(outcome)
    assert page.closed is False


@pytest.mark.asyncio
async def test_failed_navigation_after_wake_parks_the_seat_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wake that cannot reach the CSE must not leave a live host behind."""
    monkeypatch.setattr("claude_bundles.cdp_registry.list_active", lambda: [])
    _patch_dormant(
        monkeypatch,
        seat=_FakeSeat("reg-parked", CSE_A),
        relaunch=MagicMock(return_value=_reg("reg-parked")),
    )
    parked = MagicMock()
    monkeypatch.setattr("cdp_ask.followup_reattach.cdp_registry.make_dormant", parked)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.connect_cdp", _connect_factory(bad_url=True)
    )

    outcome = await ensure_cse_attached(CSE_A, holder="h")

    assert outcome.ok is False
    assert outcome.error == "reattach_navigate_failed"
    assert parked.call_args.args[0] == "reg-parked"


@pytest.mark.asyncio
async def test_park_relaunched_host_closes_tab_and_reparks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.followup_dormant import park_relaunched_host
    from cdp_ask.followup_reattach import ReattachOutcome

    page = _FakePage()
    pw = _FakePw()
    parked = MagicMock()
    monkeypatch.setattr("cdp_ask.followup_dormant.cdp_registry.make_dormant", parked)

    await park_relaunched_host(
        ReattachOutcome(
            ok=True,
            registration_id="reg-parked",
            relaunched=True,
            page=page,
            pw=pw,
        )
    )

    assert page.closed is True
    assert pw.stopped is True
    parked.assert_called_once_with("reg-parked", reason="followup_complete")


def test_reattach_runs_for_a_dormant_seat_without_the_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Waking a seat the fleet parked itself is not the caller's opt-in to make."""
    from cdp_ask.followup_dormant import reattach_reason

    monkeypatch.setattr("cdp_ask.followup_dormant.cdp_registry.list_active", lambda: [])
    req = FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x")
    assert reattach_reason(req, CSE_A) is None

    _patch_dormant(monkeypatch, seat=_FakeSeat("reg-parked", CSE_A))
    assert reattach_reason(req, CSE_A) == "dormant_seat"
    assert (
        reattach_reason(
            FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x", reattach=True),
            CSE_A,
        )
        == "requested"
    )


def test_reattach_reason_bound_seat_without_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.followup_dormant import reattach_reason

    reg = _reg("reg-1")
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.list_active", lambda: [reg]
    )
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.chat_url_for_registration",
        lambda rid: CSE_A if rid == "reg-1" else None,
    )
    req = FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x")
    assert reattach_reason(req, CSE_A) == "bound_seat"


@pytest.mark.asyncio
async def test_woken_seat_discharges_wake_debt_and_is_parked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wake is a resume, not a mint: obligations discharge and the seat re-parks.

    ``lane_created`` stays false for a woken seat precisely so the wake-discharge
    gate still fires — a minted lane cannot prove delivery to the operator's page,
    but the seat that owns the session can.
    """
    store = ExecutionStore()
    reg = _reg("reg-parked")
    _patch_list_active(monkeypatch, reg=reg, reattach_empty=True)
    _patch_dormant(
        monkeypatch,
        seat=_FakeSeat("reg-parked", CSE_A),
        relaunch=MagicMock(return_value=reg),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())
    parked = MagicMock()
    monkeypatch.setattr("cdp_ask.followup_dormant.cdp_registry.make_dormant", parked)
    deregister = MagicMock()
    monkeypatch.setattr("cdp_ask.followup.cdp_registry.deregister_lane", deregister)
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_committed",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    discharged: list[str] = []
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.resolve_wake_obligation_for_receipt",
        lambda rid: ("6885", "obl-1"),
    )
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.emit_wake_delivered_transition",
        lambda **kw: discharged.append(kw["registration_id"]),
    )

    resp = await execute_followup(
        FollowupProjectAskRequest(chat_url=CSE_A, prompt_text="x"),
        store,
    )

    assert resp.ok is True
    assert resp.reattach_used is True
    assert resp.lane_created is False
    assert discharged == ["reg-parked"]
    parked.assert_called_once_with("reg-parked", reason="followup_complete")
    deregister.assert_not_called()


@pytest.mark.asyncio
async def test_woken_seat_retain_lane_does_not_park(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wait-report: a dormant wake may resume the seat; teardown must not re-park."""
    store = ExecutionStore()
    reg = _reg("reg-parked")
    _patch_list_active(monkeypatch, reg=reg, reattach_empty=True)
    _patch_dormant(
        monkeypatch,
        seat=_FakeSeat("reg-parked", CSE_A),
        relaunch=MagicMock(return_value=reg),
    )
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())
    parked = MagicMock()
    monkeypatch.setattr("cdp_ask.followup_dormant.cdp_registry.make_dormant", parked)
    deregister = MagicMock()
    monkeypatch.setattr("cdp_ask.followup.cdp_registry.deregister_lane", deregister)
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_committed",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    discharged: list[str] = []
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.resolve_wake_obligation_for_receipt",
        lambda rid: ("6885", "obl-1"),
    )
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.emit_wake_delivered_transition",
        lambda **kw: discharged.append(kw["registration_id"]),
    )

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            retain_lane=True,
        ),
        store,
    )

    assert resp.ok is True
    assert resp.reattach_used is True
    assert resp.lane_created is False
    parked.assert_not_called()
    deregister.assert_not_called()
    assert discharged == []


@pytest.mark.asyncio
async def test_attached_followup_does_not_park(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Already-on-lane paste disconnects Playwright only — no dormant park."""
    store = ExecutionStore()
    reg = _reg("reg-live")
    _patch_list_active(monkeypatch, reg=reg)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(return_value=[CSE_A]),
    )
    parked = MagicMock()
    monkeypatch.setattr("cdp_ask.followup_dormant.cdp_registry.make_dormant", parked)
    ensure = AsyncMock()
    monkeypatch.setattr("cdp_ask.followup.ensure_cse_attached", ensure)
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_committed",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.emit_wake_delivered_transition",
        MagicMock(),
    )
    monkeypatch.setattr(
        "claude_bundles.cse_session_obligations.resolve_wake_obligation_for_receipt",
        lambda rid: ("t", "o"),
    )

    resp = await execute_followup(
        FollowupProjectAskRequest(
            chat_url=CSE_A,
            prompt_text="x",
            reattach=False,
            retain_lane=True,
        ),
        store,
    )

    assert resp.ok is True
    assert resp.reattach_used is False
    ensure.assert_not_called()
    parked.assert_not_called()
    pw.stop.assert_awaited()


@pytest.mark.asyncio
async def test_identity_omitted_dormant_attendance_wakes_the_seat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omitted identity plus a dormant attended seat resolves by waking it."""
    from cdp_ask.attended_operator import (
        AttendedResolveDormant,
        AttendedResolveSuccess,
        LivenessProbe,
    )

    store = ExecutionStore()
    reg = _reg("reg-parked")
    dormant = AttendedResolveDormant(
        registration_id="reg-parked",
        chat_url=CSE_A,
        purpose="operator-proxy",
        source="cse-session-registry",
        shadow_urls=[],
    )
    live = AttendedResolveSuccess(
        registration_id="reg-parked",
        cdp_url=reg.cdp_url,
        chat_url=CSE_A,
        purpose="operator-proxy",
        probe=LivenessProbe(live=True, checked_at=1.0),
        source="cse-session-registry",
        shadow_urls=[],
    )
    outcomes = iter([dormant, live])
    monkeypatch.setattr(
        "cdp_ask.followup_attended.resolve_attended_operator", lambda: next(outcomes)
    )
    monkeypatch.setattr("claude_bundles.cdp_registry.list_active", lambda: [reg])
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.cdp_registry.list_active", lambda: [reg]
    )
    relaunch = MagicMock(return_value=reg)
    _patch_dormant(monkeypatch, seat=_FakeSeat("reg-parked", CSE_A), relaunch=relaunch)
    monkeypatch.setattr("cdp_ask.followup_reattach.connect_cdp", _connect_factory())
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.make_dormant", MagicMock()
    )
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_A,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(prompt_text="x"),
        store,
    )

    assert resp.ok is True
    assert resp.reattach_used is True
    relaunch.assert_called_once()


@pytest.mark.asyncio
async def test_parked_lane_stored_identity_with_reattach_reaches_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Address-retry shape: parent_thread + chat_url + holder registration_id + reattach."""
    store = ExecutionStore()
    lane = "12286"
    reg = _reg("reg-stored-parked")
    snap = {
        "seat_rows": [
            {
                "registration_id": reg.registration_id,
                "parent_thread": lane,
                "purpose": "operator-proxy",
                "seat_bound_at": 1.0,
            }
        ],
        "rows": [],
        "observed_at": "t",
    }

    async def _snap() -> dict[str, Any]:
        return snap

    monkeypatch.setattr(store, "active_work_snapshot", _snap)
    _patch_list_active(monkeypatch, reg=reg)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_A]]),
    )
    ensure = AsyncMock(
        return_value=ReattachOutcome(
            ok=True,
            registration_id=reg.registration_id,
            cdp_url=reg.cdp_url,
            lane_created=False,
        )
    )
    monkeypatch.setattr("cdp_ask.followup.ensure_cse_attached", ensure)
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    paste = AsyncMock(
        return_value={
            "send_verified": True,
            "receipt": "dom_paste",
            "streaming_at_paste": False,
            "url": CSE_A,
            "pasted_at": 1.0,
        }
    )
    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_A,
            registration_id=reg.registration_id,
            reattach=True,
        ),
        store,
    )
    ensure.assert_awaited_once()
    paste.assert_awaited_once()
    assert resp.ok is True
    assert resp.reattach_used is True


@pytest.mark.asyncio
async def test_reattach_mint_syncs_registration_id_before_second_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When reattach mints host M, second resolve sees M not the stored reg R."""
    from cdp_ask.followup_envelope import FollowupCandidate, fail_followup

    store = ExecutionStore()
    lane = "12286"
    reg_m = _reg("reg-minted-M")
    seen_regs: list[str | None] = []
    events: list[Any] = []
    target = FollowupCandidate(
        registration_id=reg_m.registration_id,
        chat_url=CSE_A,
        holder="h",
        purpose="operator-proxy",
        cdp_url=reg_m.cdp_url,
    )

    async def _resolve(
        req: FollowupProjectAskRequest,
        _store: ExecutionStore,
        *,
        lane_pin: dict | None = None,
    ):
        seen_regs.append(req.registration_id)
        if len(seen_regs) == 1:
            return (
                None,
                fail_followup("cse_not_found_on_lane", url=CSE_A),
                "chat_url",
                None,
            )
        return target, None, "chat_url", None

    monkeypatch.setattr("cdp_ask.followup.resolve_followup_target", _resolve)
    monkeypatch.setattr(
        "cdp_ask.followup.ensure_cse_attached",
        AsyncMock(
            return_value=ReattachOutcome(
                ok=True,
                registration_id=reg_m.registration_id,
                cdp_url=reg_m.cdp_url,
                lane_created=True,
            )
        ),
    )
    page = MagicMock()
    page.url = CSE_A
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    paste = AsyncMock(
        return_value={
            "send_verified": True,
            "receipt": "dom_paste",
            "streaming_at_paste": False,
            "url": CSE_A,
            "pasted_at": 1.0,
        }
    )
    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", paste)

    def _capture(ev: Any) -> None:
        events.append(ev)

    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", _capture)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_A,
            registration_id="reg-stored-R",
            reattach=True,
        ),
        store,
    )
    assert seen_regs == ["reg-stored-R", reg_m.registration_id]
    assert resp.ok is True
    assert resp.lane_created is True
    assert resp.reattach_used is True
    paste.assert_awaited_once()
    assert not any(
        getattr(e, "signal", None) == "cdp_ask.followup.refused_seat_mismatch"
        for e in events
    )


@pytest.mark.asyncio
async def test_borrow_reattach_restores_prior_chat_url_on_seat_mismatch(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prior-bound host is skipped; minted bind must not stick after seat refusal."""
    reg, reg_borrowed, reg_holder_id, store = _borrow_seat_mismatch_setup(
        isolated_registry, monkeypatch, bind_prior=True
    )
    minted = _arm_reattach_mint_lane(monkeypatch, reg)
    lane = "15364"
    events: list[Any] = []

    def _capture(ev: Any) -> None:
        events.append(ev)

    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", _capture)
    monkeypatch.setattr("cdp_ask.followup_resolve.emit_followup_event", _capture)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            registration_id=reg_holder_id,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.ok is False
    assert resp.error == "operator_seat_mismatch"
    assert resp.reattach_used is True
    assert any(
        getattr(e, "signal", None) == "cdp_ask.followup.refused_seat_mismatch"
        for e in events
    )
    rid = reg_borrowed.registration_id
    bound_events = _registry_events(
        isolated_registry, event="session_address_bound", registration_id=rid
    )
    restored_events = _registry_events(
        isolated_registry, event="session_address_restored", registration_id=rid
    )
    assert [e.get("chat_url") for e in bound_events] == [CSE_PRIOR_38282]
    assert restored_events == []
    assert reg.chat_url_for_registration(rid) == CSE_PRIOR_38282
    assert reg.chat_url_for_registration(minted.registration_id) is None


@pytest.mark.asyncio
async def test_borrow_reattach_clears_unbound_host_on_seat_mismatch(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unbound borrow must not leave the refused URL attached (a:38282 unbound case)."""
    reg, reg_borrowed, reg_holder_id, store = _borrow_seat_mismatch_setup(
        isolated_registry, monkeypatch, bind_prior=False
    )
    lane = "15364"
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr("cdp_ask.followup_resolve.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            registration_id=reg_holder_id,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.error == "operator_seat_mismatch"
    rid = reg_borrowed.registration_id
    assert reg.chat_url_for_registration(rid) is None
    assert reg.attachment_for_chat_url(CSE_TARGET_38282) is None


@pytest.mark.asyncio
async def test_borrow_reattach_refusal_with_retain_lane_restores_binding(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prior-bound host is never borrowed; seat refusal does not move its chat_url."""
    reg, reg_borrowed, reg_holder_id, store = _borrow_seat_mismatch_setup(
        isolated_registry, monkeypatch, bind_prior=True
    )
    _arm_reattach_mint_lane(monkeypatch, reg)
    lane = "15364"
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr("cdp_ask.followup_resolve.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            registration_id=reg_holder_id,
            reattach=True,
            retain_lane=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.error == "operator_seat_mismatch"
    assert (
        reg.chat_url_for_registration(reg_borrowed.registration_id) == CSE_PRIOR_38282
    )


@pytest.mark.asyncio
async def test_restore_session_address_rebound_skips_stale_prior(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Atomic restore must not overwrite Q when the row rebound before the lock."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles import cdp_registry_store as store_mod

    host = reg.register_lane(
        holder="h",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    rid = host.registration_id
    assert reg.bind_session_address(rid, chat_url=CSE_TARGET_38282)
    newer = "https://claude.ai/cowork/cse_newer38282q"
    real_load = store_mod.load_active
    calls = {"n": 0}

    def _load_twice() -> dict[str, Any]:
        calls["n"] += 1
        active = real_load()
        if calls["n"] >= 2:
            row = dict(active[rid])
            row["chat_url"] = newer
            active[rid] = row
        return active

    monkeypatch.setattr(store_mod, "load_active", _load_twice)
    status = reg.restore_session_address(
        rid,
        expected_chat_url=CSE_TARGET_38282,
        restore_to=CSE_PRIOR_38282,
    )
    assert status == "rebound"
    assert reg.chat_url_for_registration(rid) == newer


@pytest.mark.asyncio
async def test_restore_session_address_clears_when_prior_held_elsewhere(
    isolated_registry: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When prior URL is attached elsewhere, refusal teardown clears the borrow."""
    import logging

    from claude_bundles import cdp_registry as reg

    caplog.set_level(logging.INFO)
    other = reg.register_lane(
        holder="other",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    borrowed = reg.register_lane(
        holder="borrow",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_session_address(other.registration_id, chat_url=CSE_PRIOR_38282)
    assert reg.bind_session_address(borrowed.registration_id, chat_url=CSE_TARGET_38282)

    from cdp_ask.followup_reattach import (
        ReattachOutcome,
        restore_borrowed_chat_url_on_refusal,
    )

    restore_borrowed_chat_url_on_refusal(
        ReattachOutcome(
            ok=True,
            registration_id=borrowed.registration_id,
            prior_chat_url=CSE_PRIOR_38282,
            reattach_bound_chat_url=CSE_TARGET_38282,
        )
    )
    assert reg.chat_url_for_registration(borrowed.registration_id) is None
    assert reg.attachment_for_chat_url(CSE_TARGET_38282) is None
    assert any("session_address_restored" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_lane_busy_skips_restore_when_inflight_paste_holds_target(
    isolated_registry: Path,
) -> None:
    """lane_busy must not restore while another followup holds the lane on this URL."""
    from claude_bundles import cdp_registry as reg

    from cdp_ask.followup import _acquire_lane, _reattach_teardown, _release_lane
    from cdp_ask.followup_reattach import ReattachOutcome

    reg_borrowed = reg.register_lane(
        holder="holder-borrow",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_session_address(
        reg_borrowed.registration_id, chat_url=CSE_TARGET_38282
    )
    assert await _acquire_lane(
        reg_borrowed.registration_id, target_chat_url=CSE_TARGET_38282
    )
    try:
        await _reattach_teardown(
            ReattachOutcome(
                ok=True,
                registration_id=reg_borrowed.registration_id,
                prior_chat_url=CSE_PRIOR_38282,
                reattach_bound_chat_url=CSE_TARGET_38282,
            ),
            retain_lane=True,
            restore_borrowed_chat_url=True,
            skip_inflight_restore=True,
        )
        assert (
            reg.chat_url_for_registration(reg_borrowed.registration_id)
            == CSE_TARGET_38282
        )
    finally:
        _release_lane(reg_borrowed.registration_id)


@pytest.mark.asyncio
async def test_second_resolve_exception_runs_restore_teardown(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshot failure after minted reattach must restore and disconnect Playwright."""
    reg, reg_borrowed, reg_holder_id, store = _borrow_seat_mismatch_setup(
        isolated_registry, monkeypatch, bind_prior=True
    )
    _arm_reattach_mint_lane(monkeypatch, reg)
    lane = "15364"
    pw = AsyncMock()
    pw.stop = AsyncMock()
    snap_calls = {"n": 0}

    async def _snap_twice() -> dict[str, Any]:
        snap_calls["n"] += 1
        if snap_calls["n"] >= 2:
            raise RuntimeError("snap unavailable")
        return {
            "seat_rows": [
                {
                    "registration_id": reg_holder_id,
                    "parent_thread": lane,
                    "purpose": "operator-proxy",
                    "seat_bound_at": 1.0,
                }
            ],
            "rows": [],
            "observed_at": "t",
        }

    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.find_page_on_lane",
        AsyncMock(return_value=(MagicMock(), pw)),
    )
    real_resolve = __import__(
        "cdp_ask.followup_resolve", fromlist=["resolve_followup_target"]
    ).resolve_followup_target
    resolve_calls = {"n": 0}

    async def _resolve_raise_second(*args: Any, **kwargs: Any) -> Any:
        resolve_calls["n"] += 1
        if resolve_calls["n"] >= 2:
            raise RuntimeError("snap unavailable")
        return await real_resolve(*args, **kwargs)

    monkeypatch.setattr(
        "cdp_ask.followup.resolve_followup_target", _resolve_raise_second
    )

    with pytest.raises(RuntimeError, match="snap unavailable"):
        await execute_followup(
            FollowupProjectAskRequest(
                prompt_text="memo",
                parent_thread="15364",
                chat_url=CSE_TARGET_38282,
                registration_id=reg_holder_id,
                reattach=True,
                purpose="operator-proxy",
            ),
            store,
        )
    pw.stop.assert_awaited()
    assert (
        reg.chat_url_for_registration(reg_borrowed.registration_id) == CSE_PRIOR_38282
    )


@pytest.mark.asyncio
async def test_paste_miss_after_reattach_restores_borrowed_chat_url(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prior-bound host skipped for reattach; page miss tears down minted bind only."""
    reg, reg_borrowed, reg_holder_id, store = _borrow_seat_mismatch_setup(
        isolated_registry, monkeypatch, bind_prior=True
    )
    _arm_reattach_mint_lane(monkeypatch, reg)
    lane = "15364"

    async def _snap_ok() -> dict[str, Any]:
        return {
            "seat_rows": [
                {
                    "registration_id": reg_borrowed.registration_id,
                    "parent_thread": lane,
                    "purpose": "operator-proxy",
                    "seat_bound_at": 1.0,
                }
            ],
            "rows": [],
            "observed_at": "t",
        }

    monkeypatch.setattr(store, "active_work_snapshot", _snap_ok)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(side_effect=[[], [CSE_TARGET_38282]]),
    )
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr("cdp_ask.followup_resolve.emit_followup_event", lambda _e: None)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            registration_id=reg_borrowed.registration_id,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.error == "operator_seat_mismatch"
    assert resp.reattach_used is True
    assert (
        reg.chat_url_for_registration(reg_borrowed.registration_id) == CSE_PRIOR_38282
    )


@pytest.mark.asyncio
async def test_refusal_teardown_skips_restore_when_host_rebound_before_teardown(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compare-and-restore must not clobber a newer binding on the borrowed host."""
    from claude_bundles import cdp_registry as reg

    from cdp_ask.followup import _reattach_teardown
    from cdp_ask.followup_reattach import ReattachOutcome

    reg_borrowed = reg.register_lane(
        holder="holder-borrow",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_session_address(
        reg_borrowed.registration_id, chat_url=CSE_PRIOR_38282
    )
    assert reg.bind_session_address(
        reg_borrowed.registration_id, chat_url=CSE_TARGET_38282
    )
    newer = "https://claude.ai/cowork/cse_newer38282"
    assert reg.bind_session_address(reg_borrowed.registration_id, chat_url=newer)

    outcome = ReattachOutcome(
        ok=True,
        registration_id=reg_borrowed.registration_id,
        cdp_url=reg_borrowed.cdp_url,
        lane_created=False,
        prior_chat_url=CSE_PRIOR_38282,
        reattach_bound_chat_url=CSE_TARGET_38282,
    )
    page = MagicMock()
    pw = AsyncMock()
    pw.stop = AsyncMock()
    outcome_with_pw = ReattachOutcome(
        ok=outcome.ok,
        registration_id=outcome.registration_id,
        cdp_url=outcome.cdp_url,
        lane_created=outcome.lane_created,
        prior_chat_url=outcome.prior_chat_url,
        reattach_bound_chat_url=outcome.reattach_bound_chat_url,
        page=page,
        pw=pw,
    )
    await _reattach_teardown(
        outcome_with_pw,
        retain_lane=False,
        restore_borrowed_chat_url=True,
    )
    assert reg.chat_url_for_registration(reg_borrowed.registration_id) == newer


@pytest.mark.asyncio
async def test_identity_omitted_second_resolve_mismatch_restores_borrow(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitted identity: a second resolve that names another seat restores and does not paste."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.dormant import dormant_for_chat_url

    from cdp_ask.followup_envelope import FollowupCandidate, fail_followup
    from cdp_ask.models import FollowupCandidateInfo

    borrowed = reg.register_lane(
        holder="holder-borrow",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_session_address(borrowed.registration_id, chat_url=CSE_PRIOR_38282)
    parked = reg.register_lane(
        holder="holder-parked",
        purpose="operator-proxy",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_session_address(parked.registration_id, chat_url=CSE_TARGET_38282)
    reg._release_driver_lock(parked.registration_id)
    assert (
        reg.make_dormant(parked.registration_id, is_listening=lambda _port: False)
        is not None
    )

    paste = AsyncMock()
    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr(
        "claude_bundles.cdp_registry.dormant_for_chat_url", dormant_for_chat_url
    )
    monkeypatch.setattr(
        "cdp_ask.followup_dormant.cdp_registry.dormant_for_chat_url",
        dormant_for_chat_url,
    )
    calls = {"n": 0}
    other_id = "reg-switched-tab"

    async def _resolve(*_args: Any, **_kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            info = FollowupCandidateInfo(
                registration_id=parked.registration_id,
                chat_url=CSE_TARGET_38282,
                holder="holder-parked",
            )
            return (
                None,
                fail_followup(
                    "attended_dormant",
                    candidates=[info],
                    url=CSE_TARGET_38282,
                ),
                None,
                None,
            )
        return (
            FollowupCandidate(
                registration_id=other_id,
                chat_url=CSE_TARGET_38282,
                holder="other",
                purpose="operator-proxy",
                cdp_url="http://127.0.0.1:9",
                target_binding="resolver",
            ),
            None,
            "attended_resolver",
            "resolver",
        )

    async def _ensure(chat_url: str, **_kwargs: Any) -> ReattachOutcome:
        assert reg.bind_session_address(borrowed.registration_id, chat_url=chat_url)
        return ReattachOutcome(
            ok=True,
            registration_id=borrowed.registration_id,
            cdp_url=borrowed.cdp_url,
            prior_chat_url=CSE_PRIOR_38282,
            reattach_bound_chat_url=chat_url,
        )

    monkeypatch.setattr("cdp_ask.followup.resolve_followup_target", _resolve)
    monkeypatch.setattr("cdp_ask.followup.ensure_cse_attached", _ensure)

    resp = await execute_followup(
        FollowupProjectAskRequest(prompt_text="memo"),
        ExecutionStore(),
    )
    assert calls["n"] == 2
    assert resp.ok is False
    assert resp.error == "reattach_seat_mismatch"
    assert resp.reattach_used is True
    paste.assert_not_awaited()
    assert reg.chat_url_for_registration(borrowed.registration_id) == CSE_PRIOR_38282


@pytest.mark.asyncio
async def test_unrelated_seat_holder_change_still_refuses_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holder moved outside this followup's reattach still refuses at the gate."""
    store = ExecutionStore()
    lane = "12286"
    events: list[Any] = []

    async def _snap() -> dict[str, Any]:
        return {
            "seat_rows": [
                {
                    "registration_id": "reg-other-holder",
                    "parent_thread": lane,
                    "purpose": "operator-proxy",
                    "seat_bound_at": 1.0,
                }
            ],
            "rows": [],
            "observed_at": "t",
        }

    monkeypatch.setattr(store, "active_work_snapshot", _snap)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.emit_followup_event",
        lambda ev: events.append(ev),
    )

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_A,
            registration_id="reg-stored-R",
            reattach=True,
        ),
        store,
    )
    assert resp.ok is False
    assert resp.error == "operator_seat_mismatch"
    assert any(
        getattr(e, "signal", None) == "cdp_ask.followup.refused_seat_mismatch"
        for e in events
    )


def _open_operator_pair(lane: str) -> tuple[Any, Any, Any]:
    """Two seat-open operator hosts on one parent_thread. Holder has the later bind."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import seat_open

    holder = reg.register_lane(
        holder="holder-open",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    borrowed = reg.register_lane(
        holder="borrow-open",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    with reg._store.ports_lock():
        active = reg._store.load_active()
        for rid, bound_at in (
            (holder.registration_id, 20.0),
            (borrowed.registration_id, 10.0),
        ):
            row = dict(active[rid])
            row["parent_thread"] = lane
            row["seat_lane"] = lane
            row["seat_bound_at"] = bound_at
            row["seat_closed_at"] = None
            row["purpose"] = "operator-proxy"
            active[rid] = row
        reg._store.write_active(active)
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert seat_open(active[borrowed.registration_id], lane)
    return reg, holder, borrowed


def _snap_from_active(reg: Any) -> dict[str, Any]:
    from claude_bundles.hop_cadence_seat_snap import seat_rows_from_registry_records

    return {
        "seat_rows": seat_rows_from_registry_records(reg._store.load_active()),
        "rows": [],
        "observed_at": "step0",
    }


def test_step0_chat_url_only_borrow_second_gate_mismatches(
    isolated_registry: Path,
) -> None:
    """Premise (a): chat_url-only bind leaves the prior holder; gate refuses."""
    from cdp_ask.followup_resolve import _lane_seat_followup_gate
    from cdp_ask.lane_admission import lane_seat_holder

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[borrowed.registration_id])
        row["chat_url"] = CSE_TARGET_38282
        row["chat_url_bound_at"] = 1.0
        active[borrowed.registration_id] = row
        reg._store.write_active(active)
    active = reg._store.load_active()
    assert active[holder.registration_id].get("seat_closed_at") is None
    assert active[borrowed.registration_id].get("seat_closed_at") is None
    snap = _snap_from_active(reg)
    projected = lane_seat_holder(snap, lane)
    assert projected["registration_id"] == holder.registration_id
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=CSE_TARGET_38282,
        registration_id=borrowed.registration_id,
        purpose="operator-proxy",
    )
    _out, err, _path = _lane_seat_followup_gate(req, None, snap)
    assert err is not None
    assert err.error == "operator_seat_mismatch"


def test_step0_full_bind_second_gate_accepts_matched_reattach_host(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsifier (b): today's full bind seats the borrow host; gate does not refuse it."""
    from claude_bundles.cdp_registry.models import seat_open

    from cdp_ask.followup_resolve import _lane_seat_followup_gate
    from cdp_ask.lane_admission import lane_seat_holder
    from services.git_integration_worker.cse_session_holders import RemoteUpsert

    monkeypatch.setattr(
        "services.git_integration_worker.cse_session_holders.upsert_holder_remote",
        lambda **_kwargs: RemoteUpsert.OK,
    )
    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    assert reg.bind_session_address(borrowed.registration_id, chat_url=CSE_TARGET_38282)
    active = reg._store.load_active()
    assert seat_open(active[borrowed.registration_id], lane)
    assert active[holder.registration_id].get("seat_closed_at") is not None
    snap = _snap_from_active(reg)
    projected = lane_seat_holder(snap, lane)
    assert projected["registration_id"] == borrowed.registration_id
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=CSE_TARGET_38282,
        registration_id=borrowed.registration_id,
        purpose="operator-proxy",
    )
    _out, err, _path = _lane_seat_followup_gate(req, None, snap)
    assert err is None


def _upsert_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from services.git_integration_worker.cse_session_holders import RemoteUpsert

    calls: list[dict[str, Any]] = []

    def _record(**kwargs: Any) -> RemoteUpsert:
        calls.append(kwargs)
        return RemoteUpsert.OK

    monkeypatch.setattr(
        "services.git_integration_worker.cse_session_holders.upsert_holder_remote",
        _record,
    )
    return calls


def _arm_split_borrow(
    monkeypatch: pytest.MonkeyPatch,
    reg: Any,
    borrowed_id: str,
    *,
    store: ExecutionStore,
) -> list[str]:
    """Navigate only *borrowed_id*; project seats from the registry; record paste order."""
    order: list[str] = []

    async def _snap() -> dict[str, Any]:
        return _snap_from_active(reg)

    monkeypatch.setattr(store, "active_work_snapshot", _snap)

    async def _scan(lane: Any) -> list[str]:
        current = reg.chat_url_for_registration(lane.registration_id)
        if current == CSE_TARGET_38282:
            return [CSE_TARGET_38282]
        return []

    monkeypatch.setattr("cdp_ask.followup_resolve.scan_lane_cse_urls", _scan)
    monkeypatch.setattr(
        "cdp_ask.followup_reattach.find_page_on_lane", AsyncMock(return_value=None)
    )

    async def _nav(lane: Any, chat_url: str) -> tuple[Any, Any] | None:
        if lane.registration_id != borrowed_id:
            return None
        page = _FakePage()
        page.url = chat_url
        return page, _FakePw()

    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", _nav)
    page = MagicMock()
    page.url = CSE_TARGET_38282
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )

    async def _paste(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        order.append("paste")
        return {
            "send_verified": True,
            "receipt": "dom_paste",
            "streaming_at_paste": False,
            "url": CSE_TARGET_38282,
            "pasted_at": 1.0,
        }

    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", _paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr("cdp_ask.followup_resolve.emit_followup_event", lambda _e: None)
    return order


@pytest.mark.asyncio
async def test_refused_borrow_keeps_both_open_seats(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1: lane_busy after chat_url-only borrow does not close either open seat."""
    from claude_bundles.cdp_registry.models import seat_open

    from cdp_ask.followup import _acquire_lane, _release_lane

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    store = ExecutionStore()
    _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)
    _upsert_spy(monkeypatch)
    assert await _acquire_lane(borrowed.registration_id)
    try:
        resp = await execute_followup(
            FollowupProjectAskRequest(
                prompt_text="memo",
                parent_thread=lane,
                chat_url=CSE_TARGET_38282,
                reattach=True,
                purpose="operator-proxy",
            ),
            store,
        )
    finally:
        _release_lane(borrowed.registration_id)
    assert resp.error == "lane_busy"
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert seat_open(active[borrowed.registration_id], lane)
    assert reg.chat_url_for_registration(borrowed.registration_id) is None


@pytest.mark.asyncio
async def test_successful_borrow_commits_seat_once_after_acquire(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2: borrow host is seated, holder upserted once, after gate and acquire."""
    from claude_bundles.cdp_registry.models import seat_open

    import cdp_ask.followup as followup_mod
    import cdp_ask.followup_resolve as resolve_mod

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    store = ExecutionStore()
    order = _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)
    upserts = _upsert_spy(monkeypatch)
    real_gate = resolve_mod._lane_seat_followup_gate
    real_acquire = followup_mod._acquire_lane
    real_commit = followup_mod._commit_reattach_seat

    def _gate(*args: Any, **kwargs: Any) -> Any:
        order.append("gate")
        return real_gate(*args, **kwargs)

    async def _acquire(*args: Any, **kwargs: Any) -> bool:
        order.append("acquire")
        return await real_acquire(*args, **kwargs)

    def _commit(*args: Any, **kwargs: Any) -> str:
        order.append("commit")
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(resolve_mod, "_lane_seat_followup_gate", _gate)
    monkeypatch.setattr(followup_mod, "_acquire_lane", _acquire)
    monkeypatch.setattr(followup_mod, "_commit_reattach_seat", _commit)
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.ok is True
    assert order == ["gate", "gate", "acquire", "commit", "paste"]
    assert len(upserts) == 1
    assert upserts[0]["registration_id"] == borrowed.registration_id
    assert upserts[0]["chat_url"] == CSE_TARGET_38282
    active = reg._store.load_active()
    assert seat_open(active[borrowed.registration_id], lane)
    assert active[holder.registration_id].get("seat_closed_at") is not None


@pytest.mark.asyncio
async def test_concurrent_seat_change_refuses_commit_without_seating(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3: seat_bound_at change after reattach refuses commit; no paste."""
    from claude_bundles.cdp_registry.models import seat_open

    import cdp_ask.followup as followup_mod

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    store = ExecutionStore()
    order = _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)
    real_acquire = followup_mod._acquire_lane

    async def _acquire(*args: Any, **kwargs: Any) -> bool:
        ok = await real_acquire(*args, **kwargs)
        if ok:
            with reg._store.ports_lock():
                active = reg._store.load_active()
                row = dict(active[holder.registration_id])
                row["seat_bound_at"] = 99.0
                active[holder.registration_id] = row
                reg._store.write_active(active)
        return ok

    monkeypatch.setattr(followup_mod, "_acquire_lane", _acquire)
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.ok is False
    assert resp.error == "reattach_seat_changed"
    assert "paste" not in order
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert seat_open(active[borrowed.registration_id], lane)
    assert active[holder.registration_id]["seat_bound_at"] == 99.0
    assert reg.chat_url_for_registration(borrowed.registration_id) is None


@pytest.mark.asyncio
async def test_idempotent_rebind_refusal_does_not_upsert_holder(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4: idempotent chat_url re-bind does not map the refused URL to the host."""
    from cdp_ask.followup import _acquire_lane, _release_lane

    lane = "15404"
    reg, _holder, borrowed = _open_operator_pair(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[borrowed.registration_id])
        row["chat_url"] = CSE_TARGET_38282
        active[borrowed.registration_id] = row
        reg._store.write_active(active)
    store = ExecutionStore()
    _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)
    upserts = _upsert_spy(monkeypatch)
    assert await _acquire_lane(borrowed.registration_id)
    try:
        resp = await execute_followup(
            FollowupProjectAskRequest(
                prompt_text="memo",
                parent_thread=lane,
                chat_url=CSE_TARGET_38282,
                reattach=True,
                purpose="operator-proxy",
            ),
            store,
        )
    finally:
        _release_lane(borrowed.registration_id)
    assert resp.error == "lane_busy"
    assert upserts == []


@pytest.mark.asyncio
async def test_commit_raise_restores_borrow_without_paste(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5: commit helper raising after acquire restores the borrow and skips paste."""
    from claude_bundles.cdp_registry.models import seat_open

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    store = ExecutionStore()
    order = _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(
        "claude_bundles.cdp_registry.session_address.apply_driving_seat_bind",
        _boom,
    )
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.error == "reattach_seat_commit_failed"
    assert "paste" not in order
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert seat_open(active[borrowed.registration_id], lane)
    assert reg.chat_url_for_registration(borrowed.registration_id) is None


def test_non_reattach_non_holder_still_mismatches(
    isolated_registry: Path,
) -> None:
    """AC6: a non-reattach request to a non-holder host is still refused."""
    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    snap = _snap_from_active(reg)
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=CSE_TARGET_38282,
        registration_id=borrowed.registration_id,
        purpose="operator-proxy",
    )
    _out, err, _path = _lane_seat_followup_gate(req, None, snap)
    assert err is not None
    assert err.error == "operator_seat_mismatch"
    assert holder.registration_id != borrowed.registration_id
    assert reg is not None


@pytest.mark.asyncio
async def test_reattach_host_on_other_lane_still_mismatches(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC6: a reattach host registered on another lane is still refused."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import seat_open

    lane = "15404"
    holder = reg.register_lane(
        holder="holder-open",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    borrowed = reg.register_lane(
        holder="borrow-other",
        purpose="operator-proxy",
        parent_thread="99999",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[holder.registration_id])
        row["seat_lane"] = lane
        row["seat_bound_at"] = 20.0
        row["seat_closed_at"] = None
        active[holder.registration_id] = row
        reg._store.write_active(active)
    store = ExecutionStore()
    _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.error == "operator_seat_mismatch"
    assert seat_open(reg._store.load_active()[holder.registration_id], lane)


@pytest.mark.asyncio
async def test_dormant_wake_resnapshots_seat_after_relaunch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wake advances seat_bound_at; the commit snapshot is the post-wake holder."""
    from cdp_ask import followup_reattach as mod

    seen: list[float] = []

    def _holder(_lane: str) -> tuple[str, float]:
        seen.append(float(len(seen) + 1))
        return "seat-1", seen[-1]

    async def _wake(_chat_url: str, *, holder: str) -> ReattachOutcome:
        assert holder == "h"
        return ReattachOutcome(
            ok=True,
            registration_id="seat-1",
            relaunched=True,
            reattach_bound_chat_url=CSE_A,
        )

    monkeypatch.setattr(
        "claude_bundles.cdp_registry.session_address.open_lane_seat_holder",
        _holder,
    )
    monkeypatch.setattr(mod, "_wake_dormant_seat", _wake)
    out = await ensure_cse_attached(
        CSE_A, holder="h", parent_thread="15404", allow_mint=False
    )
    assert out.ok is True
    assert seen == [1.0, 2.0]
    assert out.seat_snapshot_holder_id == "seat-1"
    assert out.seat_snapshot_bound_at == 2.0


def test_closed_same_lane_seat_is_not_carved_out(isolated_registry: Path) -> None:
    """A closed seat on the reattach lane still mismatches the open holder."""
    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[borrowed.registration_id])
        row["seat_closed_at"] = 5.0
        active[borrowed.registration_id] = row
        reg._store.write_active(active)
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=CSE_TARGET_38282,
        registration_id=borrowed.registration_id,
        purpose="operator-proxy",
    )
    _out, err, _path = _lane_seat_followup_gate(
        req,
        {"reattach_used": True, "outcome_reg": borrowed.registration_id},
        _snap_from_active(reg),
    )
    assert err is not None
    assert err.error == "operator_seat_mismatch"
    assert holder.registration_id != borrowed.registration_id


def _claim_chat_on_other_lane(
    reg: Any, chat_url: str, *, other_lane: str = "99999"
) -> str:
    """Positive misbinding evidence: another lane holds the same ``chat_url``."""
    foreign = reg.register_lane(
        holder="foreign-lane",
        purpose="operator-proxy",
        parent_thread=other_lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_chat_url_only(foreign.registration_id, chat_url=chat_url)
    return foreign.registration_id


def _dormant_misbound_lane_pair(
    lane: str,
    *,
    holder_chat: str,
    mint_chat: str | None,
    other_lane_claim: bool = True,
) -> tuple[Any, Any, Any]:
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import seat_open

    holder = reg.register_lane(
        holder="dormant-holder",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    minted = reg.register_lane(
        holder="reattach-mint",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    with reg._store.ports_lock():
        active = reg._store.load_active()
        hrow = dict(active[holder.registration_id])
        hrow["parent_thread"] = lane
        hrow["seat_lane"] = lane
        hrow["seat_bound_at"] = 20.0
        hrow["seat_closed_at"] = None
        hrow["chat_url"] = holder_chat
        hrow["chat_url_bound_at"] = 1.0
        active[holder.registration_id] = hrow
        mrow = dict(active[minted.registration_id])
        mrow["parent_thread"] = lane
        mrow["purpose"] = "operator-proxy"
        if mint_chat is not None:
            mrow["chat_url"] = mint_chat
            mrow["chat_url_bound_at"] = 2.0
        for key in ("seat_lane", "seat_bound_at", "seat_closed_at"):
            mrow.pop(key, None)
        active[minted.registration_id] = mrow
        reg._store.write_active(active)
    reg._release_driver_lock(holder.registration_id)
    assert (
        reg.make_dormant(holder.registration_id, is_listening=lambda _port: False)
        is not None
    )
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert not seat_open(active[minted.registration_id], lane)
    if other_lane_claim:
        _claim_chat_on_other_lane(reg, holder_chat)
    return reg, holder, minted


@pytest.mark.asyncio
async def test_dormant_misbound_gate_does_not_write_before_failed_paste(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Carve-out gate accepts without closing the holder before paste/commit."""
    from claude_bundles.cdp_registry.models import seat_open

    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    lane = "22778"
    holder_chat = "https://claude.ai/cowork/cse_01AroaPf5M91QkzySgHNZMKf"
    mint_chat = CSE_TARGET_38282
    reg, holder, minted = _dormant_misbound_lane_pair(
        lane, holder_chat=holder_chat, mint_chat=mint_chat
    )
    lane_pin: dict[str, Any] = {
        "reattach_used": True,
        "outcome_reg": minted.registration_id,
    }
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=mint_chat,
        registration_id=minted.registration_id,
        purpose="operator-proxy",
        reattach=True,
    )
    _out, err, _path = _lane_seat_followup_gate(
        req,
        lane_pin,
        _snap_from_active(reg),
    )
    assert err is None
    assert lane_pin.get("misbound_holder_reg") == holder.registration_id
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert reg.chat_url_for_registration(holder.registration_id) == holder_chat
    assert not seat_open(active[minted.registration_id], lane)

    store = ExecutionStore()
    monkeypatch.setattr(store, "active_work_snapshot", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr(
        "cdp_ask.followup.ensure_cse_attached",
        AsyncMock(
            return_value=ReattachOutcome(
                ok=True,
                registration_id=minted.registration_id,
                reattach_bound_chat_url=mint_chat,
            )
        ),
    )

    async def _fail_paste(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise RuntimeError("paste boom")

    from cdp_ask.followup import execute_followup

    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", _fail_paste)
    resp = await execute_followup(req, store)
    assert resp.ok is False
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert reg.chat_url_for_registration(holder.registration_id) == holder_chat


def test_dormant_misbound_holder_carve_out_seats_mint_without_holder_page(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dormant holder on another chat: gate accepts; commit closes misbound predecessor."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import (
        commit_reattach_driving_seat,
        open_lane_seat_holder,
    )

    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    lane = "22778"
    holder_chat = "https://claude.ai/cowork/cse_01AroaPf5M91QkzySgHNZMKf"
    mint_chat = CSE_TARGET_38282
    reg, holder, minted = _dormant_misbound_lane_pair(
        lane, holder_chat=holder_chat, mint_chat=mint_chat
    )
    nav_calls: list[str] = []

    async def _nav(*_args: Any, **_kwargs: Any) -> None:
        nav_calls.append("nav")

    monkeypatch.setattr("cdp_ask.followup_reattach._navigate_new_page", _nav)
    lane_pin: dict[str, Any] = {
        "reattach_used": True,
        "outcome_reg": minted.registration_id,
    }
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=mint_chat,
        registration_id=minted.registration_id,
        purpose="operator-proxy",
        reattach=True,
    )
    snap_holder, snap_bound = open_lane_seat_holder(lane)
    _out, err, _path = _lane_seat_followup_gate(
        req,
        lane_pin,
        _snap_from_active(reg),
    )
    assert err is None
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    _upsert_spy(monkeypatch)
    status = commit_reattach_driving_seat(
        minted.registration_id,
        chat_url=mint_chat,
        lane=lane,
        snapshot_holder_id=snap_holder,
        snapshot_seat_bound_at=snap_bound,
        misbound_holder_reg=lane_pin.get("misbound_holder_reg"),
        misbound_carve_out=bool(lane_pin.get("misbound_carve_out")),
    )
    assert status == "committed"
    active = reg._store.load_active()
    assert not seat_open(active[holder.registration_id], lane)
    assert seat_open(active[minted.registration_id], lane)
    assert active[holder.registration_id].get("seat_close_reason") == (
        "dormant_holder_misbound"
    )
    assert reg.chat_url_for_registration(holder.registration_id) is None
    assert reg.dormant_for_chat_url(holder_chat) is None
    assert nav_calls == []


def test_commit_gate_seated_misbound_carve_out_commits(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate carve-out seating the mint is not ``reattach_seat_changed`` at commit."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import (
        commit_reattach_driving_seat,
        open_lane_seat_holder,
    )

    lane = "22778"
    holder_chat = "https://claude.ai/cowork/cse_01AroaPf5M91QkzySgHNZMKf"
    mint_chat = CSE_TARGET_38282
    reg, holder, minted = _dormant_misbound_lane_pair(
        lane, holder_chat=holder_chat, mint_chat=mint_chat
    )
    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=mint_chat,
        registration_id=minted.registration_id,
        purpose="operator-proxy",
        reattach=True,
    )
    snap_holder_id, snap_bound = open_lane_seat_holder(lane)
    assert snap_holder_id == holder.registration_id
    lane_pin: dict[str, Any] = {
        "reattach_used": True,
        "outcome_reg": minted.registration_id,
    }
    _lane_seat_followup_gate(
        req,
        lane_pin,
        _snap_from_active(reg),
    )
    _upsert_spy(monkeypatch)
    status = commit_reattach_driving_seat(
        minted.registration_id,
        chat_url=mint_chat,
        lane=lane,
        snapshot_holder_id=snap_holder_id,
        snapshot_seat_bound_at=snap_bound,
        misbound_holder_reg=lane_pin.get("misbound_holder_reg"),
        misbound_carve_out=bool(lane_pin.get("misbound_carve_out")),
    )
    assert status == "committed"
    active = reg._store.load_active()
    assert seat_open(active[minted.registration_id], lane)
    assert not seat_open(active[holder.registration_id], lane)


def test_dormant_superseded_predecessor_not_retired_as_misbound(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hop superseded dormant predecessor closes as superseded, not misbound retire."""
    from claude_bundles.cdp_registry.session_address import (
        commit_reattach_driving_seat,
        open_lane_seat_holder,
    )

    lane = "22778"
    holder_chat = "https://claude.ai/cowork/cse_01AroaPf5M91QkzySgHNZMKf"
    mint_chat = CSE_TARGET_38282
    reg, holder, minted = _dormant_misbound_lane_pair(
        lane,
        holder_chat=holder_chat,
        mint_chat=mint_chat,
        other_lane_claim=False,
    )
    with reg._store.ports_lock():
        active = reg._store.load_active()
        hrow = dict(active[holder.registration_id])
        hrow["superseded_by"] = minted.registration_id
        active[holder.registration_id] = hrow
        reg._store.write_active(active)
    lane_pin: dict[str, Any] = {
        "reattach_used": True,
        "outcome_reg": minted.registration_id,
    }
    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=mint_chat,
        registration_id=minted.registration_id,
        purpose="operator-proxy",
        reattach=True,
    )
    snap_holder, snap_bound = open_lane_seat_holder(lane)
    _lane_seat_followup_gate(req, lane_pin, _snap_from_active(reg))
    _upsert_spy(monkeypatch)
    status = commit_reattach_driving_seat(
        minted.registration_id,
        chat_url=mint_chat,
        lane=lane,
        snapshot_holder_id=snap_holder,
        snapshot_seat_bound_at=snap_bound,
        misbound_holder_reg=lane_pin.get("misbound_holder_reg"),
        misbound_carve_out=bool(lane_pin.get("misbound_carve_out")),
    )
    assert status == "committed"
    active = reg._store.load_active()
    assert active[holder.registration_id].get("seat_close_reason") == "superseded"
    assert reg.chat_url_for_registration(holder.registration_id) == holder_chat
    assert active[holder.registration_id].get("chat_url") == holder_chat


def test_dormant_carve_out_cas_does_not_close_live_holder(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Misbound carve-out commit closes only the named dormant holder."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import (
        commit_reattach_driving_seat,
        open_lane_seat_holder,
    )

    lane = "22778"
    holder_chat = "https://claude.ai/cowork/cse_01AroaPf5M91QkzySgHNZMKf"
    mint_chat = CSE_TARGET_38282
    reg_mod, holder, minted = _dormant_misbound_lane_pair(
        lane, holder_chat=holder_chat, mint_chat=mint_chat
    )
    live = reg_mod.register_lane(
        holder="live-seat",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    with reg_mod._store.ports_lock():
        active = reg_mod._store.load_active()
        lrow = dict(active[live.registration_id])
        lrow["seat_lane"] = lane
        lrow["seat_bound_at"] = 10.0
        hrow = dict(active[holder.registration_id])
        hrow["seat_bound_at"] = 30.0
        active[live.registration_id] = lrow
        active[holder.registration_id] = hrow
        reg_mod._store.write_active(active)
    lane_pin: dict[str, Any] = {
        "reattach_used": True,
        "outcome_reg": minted.registration_id,
    }
    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=mint_chat,
        registration_id=minted.registration_id,
        purpose="operator-proxy",
        reattach=True,
    )
    snap_holder, snap_bound = open_lane_seat_holder(lane)
    _lane_seat_followup_gate(req, lane_pin, _snap_from_active(reg_mod))
    _upsert_spy(monkeypatch)
    status = commit_reattach_driving_seat(
        minted.registration_id,
        chat_url=mint_chat,
        lane=lane,
        snapshot_holder_id=snap_holder,
        snapshot_seat_bound_at=snap_bound,
        misbound_holder_reg=lane_pin.get("misbound_holder_reg"),
        misbound_carve_out=bool(lane_pin.get("misbound_carve_out")),
    )
    assert status == "committed"
    active = reg_mod._store.load_active()
    assert seat_open(active[live.registration_id], lane)
    assert not seat_open(active[holder.registration_id], lane)
    assert seat_open(active[minted.registration_id], lane)


def test_commit_rejects_when_seat_bound_at_does_not_match_gate(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent re-seat between gate and commit refuses when bound_at drifts."""
    from claude_bundles.cdp_registry.session_address import (
        apply_driving_seat_bind,
        commit_reattach_driving_seat,
        open_lane_seat_holder,
    )

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    _upsert_spy(monkeypatch)
    snap_holder, snap_bound = open_lane_seat_holder(lane)
    gate_bound = 42.0
    with reg._store.ports_lock():
        active = reg._store.load_active()
        apply_driving_seat_bind(active, borrowed.registration_id, now=gate_bound)
        active = reg._store.load_active()
        brow = dict(active[borrowed.registration_id])
        brow["seat_bound_at"] = gate_bound + 50.0
        active[borrowed.registration_id] = brow
        reg._store.write_active(active)
    status = commit_reattach_driving_seat(
        borrowed.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane,
        snapshot_holder_id=snap_holder,
        snapshot_seat_bound_at=snap_bound,
        gate_seated_at=gate_bound,
    )
    assert status == "refused"
    active = reg._store.load_active()
    assert float(active[borrowed.registration_id]["seat_bound_at"]) == gate_bound + 50.0


@pytest.mark.asyncio
async def test_dormant_misbound_full_followup_pastes_and_seats(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dormant misbound holder + reattach through execute_followup succeeds."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import open_lane_seat_holder

    import cdp_ask.followup as followup_mod

    lane = "22778"
    holder_chat = "https://claude.ai/cowork/cse_01AroaPf5M91QkzySgHNZMKf"
    mint_chat = CSE_TARGET_38282
    reg, holder, minted = _dormant_misbound_lane_pair(
        lane, holder_chat=holder_chat, mint_chat=None
    )
    assert reg.bind_chat_url_only(minted.registration_id, chat_url=mint_chat)
    store = ExecutionStore()
    order = _arm_split_borrow(monkeypatch, reg, minted.registration_id, store=store)

    snap_holder, snap_bound = open_lane_seat_holder(lane)
    assert snap_holder == holder.registration_id

    real_resolve = followup_mod.resolve_followup_target
    resolve_pass = 0

    async def _resolve_twice(*args: Any, **kwargs: Any) -> Any:
        nonlocal resolve_pass
        resolve_pass += 1
        if resolve_pass == 1:
            from cdp_ask.followup_envelope import fail_followup

            return None, fail_followup("attended_dormant"), "attended_dormant", None
        return await real_resolve(*args, **kwargs)

    monkeypatch.setattr(followup_mod, "resolve_followup_target", _resolve_twice)

    async def _attach(
        chat_url: str,
        **kwargs: Any,
    ) -> ReattachOutcome:
        page = _FakePage()
        page.url = chat_url
        return ReattachOutcome(
            ok=True,
            registration_id=minted.registration_id,
            cdp_url=minted.cdp_url,
            reattach_bound_chat_url=chat_url,
            seat_snapshot_holder_id=snap_holder,
            seat_snapshot_bound_at=snap_bound,
            page=page,
            pw=_FakePw(),
            lane_created=False,
        )

    monkeypatch.setattr(followup_mod, "ensure_cse_attached", _attach)

    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=mint_chat,
            purpose="operator-proxy",
            reattach=True,
        ),
        store,
    )
    assert resp.ok is True, resp.error
    assert resp.error != "reattach_seat_changed"
    assert "paste" in order
    active = reg._store.load_active()
    assert seat_open(active[minted.registration_id], lane)
    assert not seat_open(active[holder.registration_id], lane)
    assert reg.chat_url_for_registration(holder.registration_id) is None


def test_dormant_same_chat_still_mismatches(
    isolated_registry: Path,
) -> None:
    """Dormant holder on the requested chat keeps operator_seat_mismatch."""
    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    lane = "22778"
    chat = CSE_TARGET_38282
    reg, holder, minted = _dormant_misbound_lane_pair(
        lane, holder_chat=chat, mint_chat=None
    )
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=chat,
        registration_id=minted.registration_id,
        purpose="operator-proxy",
        reattach=True,
    )
    _out, err, _path = _lane_seat_followup_gate(
        req,
        {"reattach_used": True, "outcome_reg": minted.registration_id},
        _snap_from_active(reg),
    )
    assert err is not None
    assert err.error == "operator_seat_mismatch"
    assert holder.registration_id != minted.registration_id


def test_active_holder_still_mismatches(
    isolated_registry: Path,
) -> None:
    """Live holder still refuses a same-lane mint on a different chat."""
    from cdp_ask.followup_resolve import _lane_seat_followup_gate

    lane = "22778"
    reg, holder, _borrowed = _open_operator_pair(lane)
    minted = reg.register_lane(
        holder="reattach-mint",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    req = FollowupProjectAskRequest(
        prompt_text="memo",
        parent_thread=lane,
        chat_url=CSE_TARGET_38282,
        registration_id=minted.registration_id,
        purpose="operator-proxy",
        reattach=True,
    )
    _out, err, _path = _lane_seat_followup_gate(
        req,
        {"reattach_used": True, "outcome_reg": minted.registration_id},
        _snap_from_active(reg),
    )
    assert err is not None
    assert err.error == "operator_seat_mismatch"
    assert reg._store.load_active()[holder.registration_id].get("status") == "active"


def _vacant_lane_registration(lane: str) -> tuple[Any, Any]:
    """Operator host on *lane* with chat_url bound and no open seat."""
    from claude_bundles import cdp_registry as reg
    from claude_bundles.cdp_registry.models import seat_open

    host = reg.register_lane(
        holder="vacant-bind",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert reg.bind_chat_url_only(host.registration_id, chat_url=CSE_TARGET_38282)
    active = reg._store.load_active()
    assert not seat_open(active[host.registration_id], lane)
    return reg, host


@pytest.mark.asyncio
async def test_explicit_retain_lane_commits_seat_without_reattach(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit retain_lane followup seats a vacant parent_thread without reattach."""
    from claude_bundles.cdp_registry.models import seat_open

    lane = "43491-explicit-retain"
    reg, host = _vacant_lane_registration(lane)
    store = ExecutionStore()
    _upsert_spy(monkeypatch)
    page = MagicMock()
    page.url = CSE_TARGET_38282
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr(
        "cdp_ask.followup.send_followup_paste_half",
        AsyncMock(
            return_value={
                "send_verified": True,
                "receipt": "dom_paste",
                "streaming_at_paste": False,
                "url": CSE_TARGET_38282,
                "pasted_at": 1.0,
            }
        ),
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(return_value=[CSE_TARGET_38282]),
    )
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            registration_id=host.registration_id,
            purpose="operator-proxy",
            retain_lane=True,
            reattach=False,
        ),
        store,
    )
    assert resp.ok is True
    assert resp.reattach_used is False
    assert resp.seated is True
    assert resp.lane_holder == host.registration_id
    assert seat_open(reg._store.load_active()[host.registration_id], lane)


def test_commit_followup_lane_seat_refuses_foreign_holder(
    isolated_registry: Path,
) -> None:
    """Explicit commit refuses when the lane holder is a different registration."""
    from claude_bundles.cdp_registry.session_address import (
        commit_followup_lane_seat,
        open_lane_seat_holder,
    )

    lane = "43491-explicit-foreign"
    reg, holder, borrowed = _open_operator_pair(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[borrowed.registration_id])
        row["chat_url"] = CSE_TARGET_38282
        row["chat_url_bound_at"] = 1.0
        active[borrowed.registration_id] = row
        reg._store.write_active(active)
    snap_holder, snap_bound = open_lane_seat_holder(lane)
    assert snap_holder == holder.registration_id
    status = commit_followup_lane_seat(
        borrowed.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane,
        snapshot_holder_id=snap_holder,
        snapshot_seat_bound_at=snap_bound,
    )
    assert status == "refused"
    after_holder, _ = open_lane_seat_holder(lane)
    assert after_holder == holder.registration_id


def test_commit_followup_missing_registry_row_not_seated(
    isolated_registry: Path,
) -> None:
    from claude_bundles.cdp_registry.session_address import commit_followup_lane_seat

    status = commit_followup_lane_seat(
        "no-such-registration",
        chat_url=CSE_TARGET_38282,
        lane="43491-missing",
        snapshot_holder_id=None,
        snapshot_seat_bound_at=None,
    )
    assert status == "not_seated"


def test_commit_followup_refuses_parent_backfill_cross_lane_seat(
    isolated_registry: Path,
) -> None:
    """parent_thread backfill must not rewrite a seat held on another lane."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import commit_followup_lane_seat

    lane_a = "43491-seat-a"
    lane_b = "43491-seat-b"
    reg, host = _vacant_lane_registration(lane_a)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[host.registration_id])
        row["parent_thread"] = ""
        row["seat_lane"] = lane_a
        row["seat_bound_at"] = 50.0
        row["seat_closed_at"] = None
        active[host.registration_id] = row
        reg._store.write_active(active)
    assert seat_open(reg._store.load_active()[host.registration_id], lane_a)
    status = commit_followup_lane_seat(
        host.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane_b,
        snapshot_holder_id=None,
        snapshot_seat_bound_at=None,
    )
    assert status == "refused"
    row_after = reg._store.load_active()[host.registration_id]
    assert str(row_after.get("parent_thread") or "").strip() != lane_b
    assert seat_open(row_after, lane_a)


@pytest.mark.asyncio
async def test_explicit_followup_chat_url_only_refuses_occupied_lane(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """chat_url-only explicit followup cannot supersede another live lane holder."""
    from claude_bundles.cdp_registry.models import seat_open

    lane = "43491-explicit-occupied"
    reg, holder, borrowed = _open_operator_pair(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[borrowed.registration_id])
        row["chat_url"] = CSE_TARGET_38282
        row["chat_url_bound_at"] = 1.0
        active[borrowed.registration_id] = row
        reg._store.write_active(active)
    store = ExecutionStore()
    page = MagicMock()
    page.url = CSE_TARGET_38282
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(return_value=[CSE_TARGET_38282]),
    )
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            purpose="operator-proxy",
            retain_lane=True,
            reattach=False,
        ),
        store,
    )
    assert resp.ok is False
    assert resp.error == "followup_seat_changed"
    assert seat_open(reg._store.load_active()[holder.registration_id], lane)


def test_commit_vacant_snapshot_null_to_null_commits(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vacant lane at snapshot and commit: seat write proceeds."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import commit_reattach_driving_seat

    lane = "43491-a"
    reg, host = _vacant_lane_registration(lane)
    _upsert_spy(monkeypatch)
    status = commit_reattach_driving_seat(
        host.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane,
        snapshot_holder_id=None,
        snapshot_seat_bound_at=None,
    )
    assert status == "committed"
    assert seat_open(reg._store.load_active()[host.registration_id], lane)


def test_commit_vacant_snapshot_null_to_self_commits(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interim self-seat between snapshot and commit still commits."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import commit_reattach_driving_seat

    lane = "43491-b"
    reg, host = _vacant_lane_registration(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[host.registration_id])
        row["seat_lane"] = lane
        row["seat_bound_at"] = 12.0
        row["seat_closed_at"] = None
        active[host.registration_id] = row
        reg._store.write_active(active)
    _upsert_spy(monkeypatch)
    status = commit_reattach_driving_seat(
        host.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane,
        snapshot_holder_id=None,
        snapshot_seat_bound_at=None,
    )
    assert status == "committed"
    assert seat_open(reg._store.load_active()[host.registration_id], lane)


def test_commit_vacant_snapshot_null_to_other_refuses(
    isolated_registry: Path,
) -> None:
    """A different holder after a vacant snapshot refuses without seating borrow."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import commit_reattach_driving_seat

    lane = "43491-c"
    reg, host = _vacant_lane_registration(lane)
    intruder = reg.register_lane(
        holder="intruder",
        purpose="operator-proxy",
        parent_thread=lane,
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[intruder.registration_id])
        row["seat_lane"] = lane
        row["seat_bound_at"] = 99.0
        row["seat_closed_at"] = None
        active[intruder.registration_id] = row
        reg._store.write_active(active)
    status = commit_reattach_driving_seat(
        host.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane,
        snapshot_holder_id=None,
        snapshot_seat_bound_at=None,
    )
    assert status == "refused"
    assert not seat_open(reg._store.load_active()[host.registration_id], lane)


@pytest.mark.asyncio
async def test_followup_commit_not_seated_maps_reattach_not_seated(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """not_seated still pastes with seated=false and not_seated detail."""
    import cdp_ask.followup as followup_mod

    lane = "43491-d"
    reg, _holder, borrowed = _open_operator_pair(lane)
    store = ExecutionStore()
    order = _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)
    monkeypatch.setattr(
        followup_mod, "_commit_reattach_seat", lambda *_a, **_k: "not_seated"
    )
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.ok is True
    assert resp.seated is False
    assert "driving seat" in (resp.detail or "").lower()
    assert "paste" in order


@pytest.mark.asyncio
async def test_explicit_retain_not_seated_pastes_without_registry_mutation(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Null-purpose row: not_seated pastes; purpose and active census unchanged."""
    import claude_bundles.cdp_registry as cdp_registry

    lane = "43491-houseless-not-seated"
    reg, host = _vacant_lane_registration(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[host.registration_id])
        row["purpose"] = None
        row["parent_thread"] = None
        active[host.registration_id] = row
        reg._store.write_active(active)
    before_ids = set(reg._store.load_active())
    before_purpose = reg._store.load_active()[host.registration_id].get("purpose")
    list_before = {r.registration_id for r in cdp_registry.list_active()}
    store = ExecutionStore()
    order: list[str] = []
    page = MagicMock()
    page.url = CSE_TARGET_38282
    pw = AsyncMock()
    pw.stop = AsyncMock()
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=(page, pw))
    )

    async def _paste(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        order.append("paste")
        return {
            "send_verified": True,
            "receipt": "dom_committed",
            "streaming_at_paste": False,
            "url": CSE_TARGET_38282,
            "pasted_at": 1.0,
        }

    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", _paste)
    monkeypatch.setattr("cdp_ask.followup.emit_followup_event", lambda _e: None)
    monkeypatch.setattr(
        "cdp_ask.followup_resolve.scan_lane_cse_urls",
        AsyncMock(return_value=[CSE_TARGET_38282]),
    )
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            registration_id=host.registration_id,
            purpose="operator-proxy",
            retain_lane=True,
            reattach=False,
        ),
        store,
    )
    assert resp.ok is True
    assert resp.seated is False
    assert "driving seat" in (resp.detail or "").lower()
    assert "paste" in order
    after = reg._store.load_active()
    assert set(after) == before_ids
    assert after[host.registration_id].get("purpose") == before_purpose
    assert {r.registration_id for r in cdp_registry.list_active()} == list_before


def test_commit_noop_bind_returns_not_seated(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closed seat: apply_driving_seat_bind no-ops, so commit does not upsert."""
    from claude_bundles.cdp_registry.session_address import (
        commit_reattach_driving_seat,
        open_lane_seat_holder,
    )

    lane = "15404"
    reg, _holder, borrowed = _open_operator_pair(lane)
    with reg._store.ports_lock():
        active = reg._store.load_active()
        row = dict(active[borrowed.registration_id])
        row["seat_closed_at"] = 5.0
        active[borrowed.registration_id] = row
        reg._store.write_active(active)
    upserts = _upsert_spy(monkeypatch)
    holder_id, bound_at = open_lane_seat_holder(lane)
    status = commit_reattach_driving_seat(
        borrowed.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane,
        snapshot_holder_id=holder_id,
        snapshot_seat_bound_at=bound_at,
    )
    assert status == "not_seated"
    assert upserts == []


def test_upsert_exception_still_reports_committed(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holder upsert failure after the seat write does not unwind the commit."""
    from claude_bundles.cdp_registry.models import seat_open
    from claude_bundles.cdp_registry.session_address import (
        commit_reattach_driving_seat,
        open_lane_seat_holder,
    )

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)

    def _boom(**_kwargs: Any) -> bool:
        raise RuntimeError("upsert down")

    monkeypatch.setattr(
        "services.git_integration_worker.cse_session_holders.upsert_holder_remote",
        _boom,
    )
    holder_id, bound_at = open_lane_seat_holder(lane)
    status = commit_reattach_driving_seat(
        borrowed.registration_id,
        chat_url=CSE_TARGET_38282,
        lane=lane,
        snapshot_holder_id=holder_id,
        snapshot_seat_bound_at=bound_at,
    )
    assert status == "committed"
    active = reg._store.load_active()
    assert seat_open(active[borrowed.registration_id], lane)
    assert active[holder.registration_id].get("seat_closed_at") is not None


@pytest.mark.asyncio
async def test_missing_page_skips_commit_and_restores_borrow(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Page gone before paste never seats the borrow and restores chat_url."""
    from claude_bundles.cdp_registry.models import seat_open

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    store = ExecutionStore()
    _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)
    upserts = _upsert_spy(monkeypatch)
    monkeypatch.setattr(
        "cdp_ask.followup.find_page_on_lane", AsyncMock(return_value=None)
    )
    resp = await execute_followup(
        FollowupProjectAskRequest(
            prompt_text="memo",
            parent_thread=lane,
            chat_url=CSE_TARGET_38282,
            reattach=True,
            purpose="operator-proxy",
        ),
        store,
    )
    assert resp.error == "cse_not_found_on_lane"
    assert upserts == []
    active = reg._store.load_active()
    assert seat_open(active[holder.registration_id], lane)
    assert seat_open(active[borrowed.registration_id], lane)
    assert reg.chat_url_for_registration(borrowed.registration_id) is None


@pytest.mark.asyncio
async def test_paste_failure_after_commit_keeps_borrow_chat_url(
    isolated_registry: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the seat commits, a later paste failure does not restore chat_url."""
    from claude_bundles.cdp_registry.models import seat_open

    lane = "15404"
    reg, holder, borrowed = _open_operator_pair(lane)
    store = ExecutionStore()
    _arm_split_borrow(monkeypatch, reg, borrowed.registration_id, store=store)

    async def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("paste down")

    monkeypatch.setattr("cdp_ask.followup.send_followup_paste_half", _boom)
    with pytest.raises(RuntimeError, match="paste down"):
        await execute_followup(
            FollowupProjectAskRequest(
                prompt_text="memo",
                parent_thread=lane,
                chat_url=CSE_TARGET_38282,
                reattach=True,
                purpose="operator-proxy",
            ),
            store,
        )
    active = reg._store.load_active()
    assert seat_open(active[borrowed.registration_id], lane)
    assert active[holder.registration_id].get("seat_closed_at") is not None
    assert reg.chat_url_for_registration(borrowed.registration_id) == CSE_TARGET_38282


def _pool_host(host_id: str = "pool-h", *, port: int = 9225) -> dict[str, Any]:
    return {
        "registration_id": host_id,
        "status": "active",
        "port": port,
        "display": ":2",
        "profile_suffix": "pool",
        "holder": "cdp-tab-pool",
        "purpose": "tab_host",
        "holder_pid": 1,
        "started_at": 1.0,
    }


@pytest.mark.asyncio
async def test_harvest_pool_host_writes_no_row_and_closes_page(
    isolated_registry: Path,
) -> None:
    """A pool host borrow writes no chat_url and harvest teardown closes the page."""
    from claude_bundles import cdp_registry as registry

    from cdp_ask import followup_reattach as reattach
    from cdp_ask.cse_session_harvest_open import harvest_by_opening_url
    from cdp_ask.cse_session_models import HarvestRequest, HarvestResponse

    registry._store.write_active({"pool-h": _pool_host()})
    page = _FakePage()
    pw = _FakePw()
    binds: list[str] = []

    async def _find(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _open(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        return page, pw

    def _bind(registration_id: str, chat_url: str) -> bool:
        binds.append(registration_id)
        return True

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(reattach, "find_page_on_lane", _find)
    monkeypatch.setattr(reattach, "_navigate_new_page", _open)
    monkeypatch.setattr(registry, "bind_chat_url_only", _bind)
    try:

        async def _harvest(*_args: Any, **_kwargs: Any) -> HarvestResponse:
            return HarvestResponse(outcome="harvested")

        response = await harvest_by_opening_url(
            "https://claude.ai/cowork/cse_poolharvest",
            HarvestRequest(chat_url="https://claude.ai/cowork/cse_poolharvest"),
            {},
            _harvest,
        )
    finally:
        monkeypatch.undo()
    assert response.outcome == "harvested"
    assert binds == []
    assert page.closed is True
    host = registry._store.load_active()["pool-h"]
    assert not str(host.get("chat_url") or "").strip()


@pytest.mark.asyncio
async def test_followup_reattach_live_tab_is_page_only_borrow(
    isolated_registry: Path,
) -> None:
    """Reattach onto a pool host that already shows the URL does not bind the row."""
    from claude_bundles import cdp_registry as registry
    from claude_bundles.cdp_registry.models import STATUS_TAB

    from cdp_ask import followup_reattach as reattach
    from cdp_ask.followup import _reattach_teardown

    url = "https://claude.ai/cowork/cse_livetab"
    registry._store.write_active(
        {
            "pool-h": _pool_host(),
            "T1": {
                "registration_id": "T1",
                "status": STATUS_TAB,
                "host_registration_id": "pool-h",
                "port": 9225,
                "holder": "ask",
                "purpose": "ask",
                "profile_suffix": "pool",
                "target_id": "live-tgt",
                "chat_url": url,
                "display": ":2",
            },
        }
    )
    page = _FakePage()
    page.url = url
    pw = _FakePw()

    async def _find(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        return page, pw

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(reattach, "find_page_on_lane", _find)
    try:
        outcome = await reattach.ensure_cse_attached(url, holder="followup")
    finally:
        monkeypatch.undo()
    assert outcome.ok is True
    assert outcome.page_only_borrow is True
    host = registry._store.load_active()["pool-h"]
    assert not str(host.get("chat_url") or "").strip()
    await _reattach_teardown(outcome, retain_lane=False)
    assert page.closed is False


@pytest.mark.asyncio
async def test_reopened_tab_waits_for_inflight_turn(
    isolated_registry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Call-site leg: harvest and ensure wait while a tab row is in flight."""
    import asyncio

    from claude_bundles import cdp_registry as registry
    from claude_bundles.cdp_registry.execution_state import set_execution_state
    from claude_bundles.cdp_registry.models import STATUS_TAB

    from cdp_ask import followup_reattach as reattach
    from cdp_ask.cse_session_harvest_open import harvest_by_opening_url
    from cdp_ask.cse_session_models import HarvestRequest, HarvestResponse
    from cdp_ask.followup_events import emit as real_emit

    url_x = "https://claude.ai/cowork/cse_waitx"
    url_y = "https://claude.ai/cowork/cse_waity"
    events: list[Any] = []
    calls: list[str] = []

    def _capture(event: Any) -> None:
        events.append(event)
        real_emit(event)

    monkeypatch.setattr("cdp_ask.followup_events.emit", _capture)
    monkeypatch.setattr(reattach, "_REOPEN_INFLIGHT_POLL_S", 0.05)

    async def _find(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        calls.append("find_page_on_lane")
        return _FakePage(), _FakePw()

    async def _open(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        calls.append("_navigate_new_page")
        return _FakePage(), _FakePw()

    def _bind(*_args: Any, **_kwargs: Any) -> bool:
        calls.append("bind_chat_url_only")
        return True

    def _register(*_args: Any, **_kwargs: Any) -> None:
        calls.append("register_lane")
        raise AssertionError("register_lane")

    monkeypatch.setattr(reattach, "find_page_on_lane", _find)
    monkeypatch.setattr(reattach, "_navigate_new_page", _open)
    monkeypatch.setattr(registry, "bind_chat_url_only", _bind)
    monkeypatch.setattr(registry, "register_lane", _register)

    registry._store.write_active(
        {
            "R": {
                "registration_id": "R",
                "status": "active",
                "port": 9226,
                "display": ":2",
                "profile_suffix": "host-r",
                "holder": "ask",
                "purpose": "operator-proxy",
                "chat_url": url_y,
                "holder_pid": 1,
                "started_at": 1.0,
            }
        }
    )
    set_execution_state("R", execution_id="exec-y", state="streaming", reason="test")
    host_task = asyncio.create_task(
        reattach.ensure_cse_attached(url_y, holder="followup")
    )
    await asyncio.wait_for(host_task, timeout=2)
    assert "find_page_on_lane" in calls
    assert not any(
        getattr(event, "signal", "") == "cdp_ask.reopen.inflight_wait"
        and (getattr(event, "payload", {}) or {}).get("chat_url") == url_y
        for event in events
    )

    calls.clear()
    registry._store.write_active(
        {
            "H": _pool_host(),
            "T": {
                "registration_id": "T",
                "status": STATUS_TAB,
                "host_registration_id": "H",
                "port": 9225,
                "holder": "ask",
                "purpose": "ask",
                "profile_suffix": "pool",
                "target_id": "tgt-t",
                "chat_url": url_x,
                "display": ":2",
            },
        }
    )
    set_execution_state("T", execution_id="exec-x", state="streaming", reason="test")
    events.clear()

    async def _harvest(*_args: Any, **_kwargs: Any) -> HarvestResponse:
        return HarvestResponse(outcome="harvested")

    harvest_task = asyncio.create_task(
        harvest_by_opening_url(
            url_x,
            HarvestRequest(chat_url=url_x),
            {},
            _harvest,
        )
    )
    ensure_task = asyncio.create_task(
        reattach.ensure_cse_attached(url_x, holder="followup")
    )
    await asyncio.sleep(0.1)
    assert calls == []
    assert any(
        getattr(event, "signal", "") == "cdp_ask.reopen.inflight_wait"
        and (getattr(event, "payload", {}) or {}).get("phase") == "started"
        for event in events
    )
    set_execution_state("T", execution_id="exec-x", state="completed", reason="test")
    outcome = await asyncio.wait_for(ensure_task, timeout=2)
    await asyncio.wait_for(harvest_task, timeout=2)
    assert outcome.ok is True
    assert "find_page_on_lane" in calls
    assert any(
        getattr(event, "signal", "") == "cdp_ask.reopen.inflight_wait"
        and (getattr(event, "payload", {}) or {}).get("phase") == "cleared"
        for event in events
    )
