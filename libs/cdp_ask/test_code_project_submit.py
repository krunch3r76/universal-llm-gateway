"""Hermetic tests for claude.ai/code/project preflight and submit."""

from __future__ import annotations

from typing import Any

import pytest
from chat_harvest.readonly_cdp import set_open_connection

from cdp_ask.code_project_submit import (
    CodeProjectPreflightRequest,
    CodeProjectSubmitRequest,
    clear_delivery_receipts_for_tests,
    execute_preflight,
    execute_submit,
    payload_sha256,
)

PROJECT_URL = "https://claude.ai/code/project/chan_abc"
TARGET_ID = "CA2C4AD215D8048E78D243024646405D"
MODEL_ARIA = "Model: Fable 5.2"


class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str) -> None:
        self._page = page
        self._selector = selector

    async def count(self) -> int:
        if "code-prompt-send" in self._selector:
            return 1 if self._page.send_enabled else 0
        return 1

    async def is_disabled(self) -> bool:
        return not self._page.send_enabled

    async def click(self) -> None:
        if "code-prompt-send" in self._selector:
            self._page.clicked_send = True
            self._page._commit_send()

    async def evaluate(self, _expr: str, arg: Any) -> None:
        if "code-prompt-input" in self._selector:
            self._page.filled = True
            self._page.draft = str(arg)


class _FakePage:
    def __init__(self) -> None:
        self.url = PROJECT_URL
        self.target_id = TARGET_ID
        self.draft = "draft in composer"
        self.model_aria = MODEL_ARIA
        self.turns: list[dict[str, str]] = []
        self.stop_visible = False
        self.dialog_visible = False
        self.send_enabled = True
        self.filled = False
        self.clicked_send = False
        self._wait_calls = 0

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def evaluate(self, _js: str) -> dict[str, Any]:
        return {
            "draft": self.draft,
            "modelAria": self.model_aria,
            "stopVisible": self.stop_visible,
            "dialogVisible": self.dialog_visible,
            "turns": [{"key": t["key"], "text": t["text"]} for t in self.turns],
        }

    async def wait_for_timeout(self, _ms: int) -> None:
        self._wait_calls += 1
        if self.clicked_send and self._wait_calls == 1:
            self._commit_send()

    def _commit_send(self) -> None:
        from cdp_ask.code_project_submit import normalize_project_text

        text = normalize_project_text(self.draft)
        if not text:
            return
        self.turns.append({"key": f"turn-{len(self.turns) + 1}", "text": text})
        self.draft = ""


class _FakePw:
    async def stop(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_receipts() -> None:
    clear_delivery_receipts_for_tests()
    set_open_connection(None)
    yield
    clear_delivery_receipts_for_tests()
    set_open_connection(None)


def _patch_tabs(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Readonly:
        def __init__(self, _base: str) -> None:
            pass

        def list_page_targets(self) -> list[dict[str, str]]:
            return [{"type": "page", "id": TARGET_ID, "url": PROJECT_URL}]

    monkeypatch.setattr("cdp_ask.code_project_page.ReadonlyCDP", _Readonly)


def _patch_page(monkeypatch: pytest.MonkeyPatch, page: _FakePage) -> None:
    async def _attach(_cdp: str, _tid: str) -> tuple[Any, Any]:
        return page, _FakePw()

    monkeypatch.setattr("cdp_ask.code_project_submit.attach_page", _attach)


@pytest.mark.asyncio
async def test_attach_page_dials_bridge_rewritten_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialed: list[str] = []

    async def _connect_cdp(url: str) -> tuple[Any, Any, Any, Any]:
        dialed.append(url)
        return None, None, None, None

    async def _select(_ctx: Any, target_id: str) -> _FakePage:
        assert target_id == TARGET_ID
        return _FakePage()

    monkeypatch.setattr("cdp_ask.code_project_page.connect_cdp", _connect_cdp)
    monkeypatch.setattr(
        "cdp_ask.code_project_page.bridge_dial_url",
        lambda base: f"http://172.18.0.1:9343/from-{base}",
    )
    monkeypatch.setattr(
        "cdp_ask.code_project_page.select_page_by_target_id", _select
    )
    from cdp_ask.code_project_page import attach_page

    page, pw = await attach_page("http://127.0.0.1:9343", TARGET_ID)
    assert isinstance(page, _FakePage)
    assert pw is None
    assert dialed == ["http://172.18.0.1:9343/from-http://127.0.0.1:9343"]


def _patch_fingerprint(monkeypatch: pytest.MonkeyPatch, chip: str = "absent") -> None:
    async def _fp(_page: Any) -> dict[str, Any]:
        approval = None
        if chip != "absent":
            approval = {"aria": chip, "text": chip, "via": "text"}
        return {"title": "Code", "mode": None, "approval": approval, "url": PROJECT_URL}

    monkeypatch.setattr("cdp_ask.code_project_page.compose_mode_fingerprint", _fp)


@pytest.mark.asyncio
async def test_preflight_explicit_grant_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _FakePage()
    _patch_tabs(monkeypatch)
    _patch_page(monkeypatch, page)
    _patch_fingerprint(monkeypatch, "absent")
    result = await execute_preflight(
        CodeProjectPreflightRequest(url=PROJECT_URL, grant="explicit")
    )
    assert result["outcome"] == "ready"
    assert result["target_id"] == TARGET_ID
    assert result["model_aria"] == MODEL_ARIA
    assert result["draft_sha256"] == payload_sha256(page.draft)
    assert page.filled is False
    assert page.clicked_send is False


@pytest.mark.asyncio
async def test_missing_grant_skips_cdp(monkeypatch: pytest.MonkeyPatch) -> None:
    constructed: list[str] = []

    class _Readonly:
        def __init__(self, base: str) -> None:
            constructed.append(base)

        def list_page_targets(self) -> list[dict[str, str]]:
            raise AssertionError("must not list targets")

    monkeypatch.setattr("cdp_ask.code_project_page.ReadonlyCDP", _Readonly)
    result = await execute_preflight(
        CodeProjectPreflightRequest(url=PROJECT_URL, grant=None)
    )
    assert result["code"] == "grant_required"
    assert constructed == []


@pytest.mark.parametrize("chip", ["manual", "unknown"])
@pytest.mark.asyncio
async def test_permission_refused_on_chip(
    monkeypatch: pytest.MonkeyPatch, chip: str
) -> None:
    page = _FakePage()
    before = page.draft
    _patch_tabs(monkeypatch)
    _patch_page(monkeypatch, page)
    _patch_fingerprint(monkeypatch, chip)
    result = await execute_preflight(
        CodeProjectPreflightRequest(url=PROJECT_URL, grant="operator")
    )
    assert result["code"] == "permission_refused"
    assert page.draft == before
    assert page.clicked_send is False


@pytest.mark.asyncio
async def test_permission_refused_on_dialog(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _FakePage()
    page.dialog_visible = True
    _patch_tabs(monkeypatch)
    _patch_page(monkeypatch, page)
    _patch_fingerprint(monkeypatch, "absent")
    result = await execute_preflight(
        CodeProjectPreflightRequest(url=PROJECT_URL, grant="explicit")
    )
    assert result["code"] == "permission_refused"


@pytest.mark.asyncio
async def test_absent_chip_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_tabs(monkeypatch)
    _patch_page(monkeypatch, _FakePage())
    _patch_fingerprint(monkeypatch, "absent")
    result = await execute_preflight(
        CodeProjectPreflightRequest(url=PROJECT_URL, grant="explicit")
    )
    assert result["outcome"] == "ready"


@pytest.mark.asyncio
async def test_submit_conflict_on_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _FakePage()
    _patch_tabs(monkeypatch)
    _patch_page(monkeypatch, page)
    _patch_fingerprint(monkeypatch, "absent")
    payload = "send me"
    result = await execute_submit(
        CodeProjectSubmitRequest(
            url=PROJECT_URL,
            grant="explicit",
            target_id=TARGET_ID,
            model_aria="Model: wrong",
            draft_sha256=payload_sha256(page.draft),
            payload=payload,
            payload_sha256=payload_sha256(payload),
        )
    )
    assert result["code"] == "conflict"
    assert page.filled is False
    assert page.clicked_send is False


@pytest.mark.asyncio
async def test_submit_returns_existing_turn_without_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = "already sent"
    page = _FakePage()
    page.turns = [{"key": "turn-existing", "text": payload}]
    _patch_tabs(monkeypatch)
    _patch_page(monkeypatch, page)
    _patch_fingerprint(monkeypatch, "absent")
    result = await execute_submit(
        CodeProjectSubmitRequest(
            url=PROJECT_URL,
            grant="explicit",
            target_id=TARGET_ID,
            model_aria=MODEL_ARIA,
            draft_sha256=payload_sha256(page.draft),
            payload=payload,
            payload_sha256=payload_sha256(payload),
        )
    )
    assert result["outcome"] == "delivered"
    assert result["delivery"]["turn_key"] == "turn-existing"
    assert page.clicked_send is False


@pytest.mark.asyncio
async def test_submit_success_delivers_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _FakePage()
    payload = "fresh payload"
    _patch_tabs(monkeypatch)
    _patch_page(monkeypatch, page)
    _patch_fingerprint(monkeypatch, "skip")
    result = await execute_submit(
        CodeProjectSubmitRequest(
            url=PROJECT_URL,
            grant="operator",
            target_id=TARGET_ID,
            model_aria=MODEL_ARIA,
            draft_sha256=payload_sha256(page.draft),
            payload=payload,
            payload_sha256=payload_sha256(payload),
            operation_id="op-1",
        )
    )
    assert result["outcome"] == "delivered"
    assert result["delivery"]["turn_key"] == "turn-1"
    assert result["delivery"]["payload_sha256"] == payload_sha256(payload)
    assert result["delivery"]["operation_id"] == "op-1"
    assert result["consumption"] is None
    assert result["disposition"] is None
    assert result["action"] is None
    assert page.clicked_send is True
