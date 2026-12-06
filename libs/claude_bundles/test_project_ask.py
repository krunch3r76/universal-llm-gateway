"""Unit tests for project-ask helpers (no CDP)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_bundles import cdp_registry as reg
from claude_bundles import project_ask_abort as abort
from claude_bundles.chat_reply_wait import HarvestIncompleteError
from claude_bundles.chat_session_hygiene import _page_score
from claude_bundles.project_ask import (
    _archive_body_section,
    _compose_model_selected,
    archive_harvest,
    finalize_scrape_body,
    project_ask_on_page,
    read_archive_execution_id,
    strip_thinking_prefix,
    submit_control_names,
)
from claude_bundles.project_chrome import project_url

pytestmark = pytest.mark.offline


@pytest.fixture
def isolated_registry(monkeypatch: pytest.MonkeyPatch, tmp_path):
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
    monkeypatch.setattr(reg, "PORT_RANGE", range(9223, 9226))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setattr(
        reg.cdp_lane,
        "profile_for",
        lambda suffix: profiles / f"claude-ai-chrome-profile-{suffix}",
    )
    return root


def _noop_launch(port: int, profile):
    profile.mkdir(parents=True, exist_ok=True)
    return 1


def test_project_url_shape() -> None:
    uuid = "019f6917-2ab2-772c-a1ec-f88434b08e32"
    assert project_url(uuid) == f"https://claude.ai/cowork/project/{uuid}"


def test_page_score_prefers_chat_over_project() -> None:
    assert _page_score("https://claude.ai/chat/abc") > _page_score(
        "https://claude.ai/cowork/project/019f6917-2ab2-772c-a1ec-f88434b08e32"
    )


def test_strip_thinking_prefix() -> None:
    raw = (
        "Thinking about concerns with this request\n"
        "Thinking about concerns with this request\n\n"
        "ASK_HARNESS_OK\nPROJECT=SCC\n"
    )
    cleaned = strip_thinking_prefix(raw)
    assert cleaned.startswith("ASK_HARNESS_OK")
    assert "Thinking about" not in cleaned


def test_finalize_scrape_body_drops_37508_chrome_keeps_command() -> None:
    raw = (
        "Claude responded: VERDICT: Change\n"
        "Used toys integration, loaded tools, loaded a skill\n"
        "\ue027\n"
        "Used toys integration, loaded tools, loaded a skill\n"
        "\n"
        "VERDICT: Change\n"
        'not `$ULG_REPO`: HOME="$(getent passwd "$(id -un)" | cut -d: -f6)" '
        "/mnt/torus/projects/universal-llm-gateway/scripts/cursor/"
        "install-ecosystem-plugin.sh\n"
        "3 minutes ago"
    )
    cleaned = finalize_scrape_body(raw)
    assert "Used toys integration" not in cleaned
    assert "3 minutes ago" not in cleaned
    assert "Claude responded:" not in cleaned
    assert "VERDICT: Change" in cleaned
    assert "$ULG_REPO" in cleaned
    assert "install-ecosystem-plugin.sh" in cleaned


def test_finalize_scrape_body_strips_named_loaded_skills_badge() -> None:
    raw = (
        "Loaded the reasoning-posture and hypothesize-simulate skills\n"
        "Loaded the reasoning-posture and hypothesize-simulate skills\n\n"
        "SMOKE_OK line one\nSMOKE_OK line two"
    )
    cleaned = finalize_scrape_body(raw)
    assert "Loaded the reasoning-posture" not in cleaned
    assert cleaned.startswith("SMOKE_OK line one")


def test_finalize_scrape_body_keeps_code_block_brace_lines() -> None:
    raw = "Here is the patch:\n```python\ndef f(x):\n    return x\n}\n```\n---\ndone\n"
    cleaned = finalize_scrape_body(raw)
    assert "}\n```" in cleaned.replace("\r", "")
    assert "---" in cleaned
    assert "def f(x):" in cleaned


def test_submit_control_names_cowork_before_chat() -> None:
    """Friction 24609 — Cowork Start task precedes Chat Send message."""
    names = submit_control_names()
    assert names[0] == "Start task"
    assert "Send message" in names


def test_archive_harvest_stamps_stargate_execution_id(tmp_path: Path) -> None:
    archive = tmp_path / "harvest.md"
    archive_harvest(
        body="ok",
        url="https://claude.ai/cowork/cse_015Wj9BxzFrBhp6D5jPoQW7D",
        project_uuid="",
        model={"ok": True},
        attested_model="sonnet-5",
        archive_path=str(archive),
        execution_id="sat" + "a" * 29,
        stargate_execution_id="eddc877e-3f63-439a-a115-994b2856200f",
    )
    text = archive.read_text(encoding="utf-8")
    assert "- stargate_execution_id: `eddc877e-3f63-439a-a115-994b2856200f`" in text
    assert "- execution_id: `" + ("sat" + "a" * 29) + "`" in text


def test_archive_harvest_same_execution_growth_rewrites(tmp_path: Path) -> None:
    archive = tmp_path / "harvest.md"
    execution_id = "exec" + "a" * 28
    uri = archive_harvest(
        body="first",
        url="https://claude.ai/new",
        project_uuid="",
        model={"ok": True},
        attested_model="opus-4.8",
        archive_path=str(archive),
        execution_id=execution_id,
    )
    assert uri.startswith("file://")
    assert read_archive_execution_id(str(archive)) == execution_id
    archive_harvest(
        body="second body",
        url="https://claude.ai/new",
        project_uuid="",
        model={"ok": True},
        attested_model="opus-4.8",
        archive_path=str(archive),
        execution_id=execution_id,
    )
    assert "second body" in archive.read_text(encoding="utf-8")


def test_archive_harvest_hostile_banner_does_not_corrupt_body(tmp_path: Path) -> None:
    """Newline plus a body marker, and backticks, stay inside one metadata line."""
    archive = tmp_path / "harvest.md"
    body = "REAL BODY"
    archive_harvest(
        body=body,
        url="https://claude.ai/cowork/cse_hostileBanner1",
        project_uuid="",
        model={"ok": True},
        attested_model="opus-4.8",
        archive_path=str(archive),
        execution_id="exec" + "h" * 28,
        error_banner_text="hello\n## Body\n\nFAKE`tick",
        error_banner_match="m`x\ny",
    )
    text = archive.read_text(encoding="utf-8")
    head, section = text.split("## Body\n\n", 1)
    assert section.strip() == body
    assert _archive_body_section(text).strip() == body
    assert "## Body\n\n" not in head
    text_line = next(
        line for line in head.splitlines() if line.startswith("- error_banner_text:")
    )
    match_line = next(
        line for line in head.splitlines() if line.startswith("- error_banner_match:")
    )
    assert text_line.count("`") == 2
    assert match_line.count("`") == 2
    assert "FAKE'tick" in text_line
    assert "FAKE`tick" not in text
    assert "hello ## Body FAKE'tick" in text_line
    assert "m'x y" in match_line


def test_archive_harvest_same_body_rewrite_accepts_banner(tmp_path: Path) -> None:
    """Same execution and same body still passes the clobber guard."""
    archive = tmp_path / "harvest.md"
    execution_id = "exec" + "c" * 28
    archive_harvest(
        body="same",
        url="https://claude.ai/new",
        project_uuid="",
        model={"ok": True},
        attested_model="opus-4.8",
        archive_path=str(archive),
        execution_id=execution_id,
    )
    archive_harvest(
        body="same",
        url="https://claude.ai/new",
        project_uuid="",
        model={"ok": True},
        attested_model="opus-4.8",
        archive_path=str(archive),
        execution_id=execution_id,
        error_banner_text="You've hit your weekly limit",
    )
    text = archive.read_text(encoding="utf-8")
    assert _archive_body_section(text).strip() == "same"
    assert "You've hit your weekly limit" in text


def test_archive_harvest_foreign_execution_refused(tmp_path: Path) -> None:
    archive = tmp_path / "harvest.md"
    archive_harvest(
        body="first",
        url="https://claude.ai/new",
        project_uuid="",
        model={"ok": True},
        attested_model="opus-4.8",
        archive_path=str(archive),
        execution_id="exec" + "a" * 28,
    )
    with pytest.raises(RuntimeError, match="foreign execution"):
        archive_harvest(
            body="clobber",
            url="https://claude.ai/new",
            project_uuid="",
            model={"ok": True},
            attested_model="opus-4.8",
            archive_path=str(archive),
            execution_id="exec" + "b" * 28,
        )


def test_emit_detached_status(capsys: pytest.CaptureFixture[str]) -> None:
    abort.emit_detached_status("abc123")
    out = capsys.readouterr().out
    assert "status=detached_remote_running registration_id=abc123" in out


def test_abort_cleanup_non_owner_emits_detached_not_kill(
    isolated_registry,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    r = reg.register_lane(
        holder="remote-driver",
        purpose="ask",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg._release_driver_lock(r.registration_id)
    active = reg._load_active()
    active[r.registration_id] = dict(active[r.registration_id])
    active[r.registration_id]["holder_pid"] = os.getpid() + 99999
    monkeypatch.setattr(reg._store, "load_active", lambda: active)
    monkeypatch.setattr(reg, "is_driver_lock_held", lambda _rid: True)
    killed: list[str] = []
    monkeypatch.setattr(
        abort,
        "bounded_stop_via_cdp",
        lambda _url, target_id=None: killed.append("stop"),
    )
    monkeypatch.setattr(
        abort, "deregister_on_exit", lambda *_a, **_k: killed.append("kill")
    )
    abort._ABORT_DONE = False
    abort.abort_cleanup(r, purpose="ask")
    assert killed == []
    assert "status=detached_remote_running" in capsys.readouterr().out


def test_abort_cleanup_orphan_reap_noop_on_port_reassign(
    isolated_registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = reg.register_lane(
        holder="remote-driver",
        purpose="ask",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    reg._release_driver_lock(r.registration_id)
    killed: list[str] = []
    monkeypatch.setattr(
        abort,
        "bounded_stop_via_cdp",
        lambda _url, target_id=None: killed.append("stop"),
    )
    monkeypatch.setattr(
        abort, "deregister_on_exit", lambda *_a, **_k: killed.append("kill")
    )
    monkeypatch.setattr(abort, "registration_owns_port", lambda *_a, **_k: False)
    abort._ABORT_DONE = False
    abort.abort_cleanup(r, purpose="ask")
    assert killed == []


def test_abort_cleanup_owner_still_kills(
    isolated_registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = reg.register_lane(
        holder="owner",
        purpose="ask",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    killed: list[str] = []
    monkeypatch.setattr(
        abort,
        "bounded_stop_via_cdp",
        lambda _url, target_id=None: (
            killed.append("stop") or abort.AttestResult(has_stop=False, probe_ok=True)
        ),
    )
    monkeypatch.setattr(
        abort, "deregister_on_exit", lambda *_a, **_k: killed.append("kill")
    )
    abort._ABORT_DONE = False
    abort.abort_cleanup(r, purpose="ask")
    assert killed == ["stop", "kill"]
    reg._release_driver_lock(r.registration_id)


def test_registration_owns_port_rejects_reassigned(
    isolated_registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = reg.register_lane(
        holder="a",
        launch_chrome=_noop_launch,
        is_listening=lambda _p: False,
        job=None,
    )
    assert abort.registration_owns_port(r.registration_id, r.port)
    active = reg._load_active()
    active[r.registration_id] = dict(active[r.registration_id])
    active[r.registration_id]["port"] = r.port + 1
    monkeypatch.setattr(reg._store, "load_active", lambda: active)
    assert not abort.registration_owns_port(r.registration_id, r.port)
    reg._release_driver_lock(r.registration_id)


@pytest.mark.asyncio
async def test_submit_composer_draft_manual_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permission Manual fails the ship gate; Start task is not clicked."""
    fp = {
        "title": "New session - Claude",
        "mode": "cowork",
        "approval": {"aria": "", "text": "Manual", "via": "text"},
        "url": "https://claude.ai/new",
    }

    async def fake_ensure(_page) -> dict:
        return {"ok": False, "after": fp}

    monkeypatch.setattr(
        "claude_bundles.chat_cowork_mode.ensure_approval_auto",
        fake_ensure,
    )
    click = AsyncMock()
    monkeypatch.setattr(
        "claude_bundles.composer_submit.click_submit_button",
        click,
    )
    from claude_bundles.project_ask import _submit_composer_draft

    page = AsyncMock()
    page.url = "https://claude.ai/new"
    with pytest.raises(
        RuntimeError,
        match=r"cowork dispatch refused.*\(need Permission mode Skip or Auto\)",
    ):
        await _submit_composer_draft(page, composer=AsyncMock(), draft_text="hi")
    click.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_composer_draft_auto_passes_ship_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permission Auto passes the ship gate; /new uses live_discover submit."""
    fp = {
        "title": "New session - Claude",
        "mode": "chat",
        "title_fingerprint": "new_session",
        "approval": {
            "aria": "",
            "text": "Auto",
            "via": "text",
            "labelledby": "Permission mode: Auto",
        },
        "url": "https://claude.ai/new",
        "compose_readiness": {"ready": True},
    }

    async def fake_ensure(_page) -> dict:
        return {"ok": True, "after": fp}

    submit = AsyncMock()
    monkeypatch.setattr(
        "claude_bundles.chat_cowork_mode.ensure_approval_auto",
        fake_ensure,
    )
    monkeypatch.setattr(
        "claude_bundles.composer_submit.submit_composer_content",
        submit,
    )
    from claude_bundles.project_ask import _submit_composer_draft

    page = MagicMock()
    page.url = "https://claude.ai/new"

    await _submit_composer_draft(page, composer=AsyncMock(), draft_text="hi")
    submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_project_ask_on_page_archives_harvest_banner(tmp_path: Path) -> None:
    """Non-converse archive writes the same banner fields the converse path does."""
    from claude_bundles.cowork_output_download import HarvestBody

    page = AsyncMock()
    page.url = "https://claude.ai/cowork/cse_bannerArchive"
    captured: dict = {}

    def _archive(**kwargs):
        captured.update(kwargs)
        return "cortex://notes/system/threads/cdp-ask-archive-banner.md"

    with (
        patch(
            "claude_bundles.project_ask._compose_model_selected",
            new=AsyncMock(return_value={"ok": True}),
        ),
        patch(
            "claude_bundles.project_ask.harvest_assistant",
            new=AsyncMock(return_value={"anchor_matches": 0}),
        ),
        patch("claude_bundles.project_ask.send_prompt", new=AsyncMock()),
        patch(
            "claude_bundles.project_ask.wait_assistant_reply",
            new=AsyncMock(
                return_value={
                    "body": "Seat answer long enough to archive.",
                    "url": page.url,
                    "error_banner_text": "You've hit your weekly limit",
                    "error_banner_match": "weekly limit",
                }
            ),
        ),
        patch(
            "claude_bundles.project_ask.resolve_harvest_body",
            new=AsyncMock(
                return_value=HarvestBody(
                    content="Seat answer long enough to archive.", provenance="chat"
                )
            ),
        ),
        patch("claude_bundles.project_ask.archive_harvest", side_effect=_archive),
    ):
        result = await project_ask_on_page(
            page,
            "ask prompt",
            project_uuid="019f6917-2ab2-772c-a1ec-f88434b08e32",
            model="opus-5",
            delete_after=False,
            archive_path=str(tmp_path / "archive.md"),
            execution_id="c" * 32,
        )

    assert result.ok is True
    assert captured["error_banner_text"] == "You've hit your weekly limit"
    assert captured["error_banner_match"] == "weekly limit"


@pytest.mark.asyncio
async def test_project_ask_on_page_harvest_incomplete_preserves_body() -> None:
    """a:37226 review A2 — project_ask_on_page must keep last scrape."""
    page = AsyncMock()
    page.url = "https://claude.ai/cowork/cse_01DySavjf3QUK1oDU9NC9McG"
    partial = "Project ask review mid-body. " + ("z" * 150)

    with (
        patch(
            "claude_bundles.project_ask._compose_model_selected",
            new=AsyncMock(return_value={"ok": True}),
        ),
        patch(
            "claude_bundles.project_ask.harvest_assistant",
            new=AsyncMock(return_value={"count": 1}),
        ),
        patch(
            "claude_bundles.project_ask.send_prompt",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.project_ask.wait_assistant_reply",
            new=AsyncMock(
                side_effect=HarvestIncompleteError(
                    "timed out incomplete (base_len=0, last=6969, n=6) — ¬delete",
                    body=partial,
                )
            ),
        ),
    ):
        result = await project_ask_on_page(
            page,
            "review prompt",
            project_uuid="019f6917-2ab2-772c-a1ec-f88434b08e32",
            model="opus-5",
            delete_after=False,
            purpose="review",
        )

    assert result.ok is False
    assert result.body == partial
    assert result.body_len == len(partial)
    assert result.body_len > 0
    assert "timed out incomplete" in (result.error or "")


@pytest.mark.parametrize("field", ["current_model", "model_ran"])
@pytest.mark.asyncio
async def test_project_ask_on_page_code_model_mismatch_fails_before_send_prompt(
    field: str,
) -> None:
    """B2: /code mismatch on the on_page entry fails before send_prompt."""
    page = AsyncMock()
    page.url = "https://claude.ai/code"
    model_info = {
        "ok": True,
        "step": "code_surface_page_model",
        field: "Model: Opus 5.5 Medium",
    }
    send_prompt = AsyncMock()
    wait_reply = AsyncMock()

    with (
        patch(
            "claude_bundles.project_ask._compose_model_selected",
            new=AsyncMock(return_value=model_info),
        ),
        patch(
            "claude_bundles.project_ask.harvest_assistant",
            new=AsyncMock(return_value={"count": 0}),
        ),
        patch("claude_bundles.project_ask.send_prompt", new=send_prompt),
        patch("claude_bundles.project_ask.wait_assistant_reply", new=wait_reply),
    ):
        result = await project_ask_on_page(
            page,
            "diagnose only",
            project_uuid="019f6917-2ab2-772c-a1ec-f88434b08e32",
            model="sonnet-5-5",
            delete_after=False,
            claude_surface="code",
        )

    send_prompt.assert_not_awaited()
    wait_reply.assert_not_awaited()
    assert result.ok is False
    assert result.body == ""
    assert result.body_len == 0
    assert result.delete_after is None
    assert result.model == model_info
    assert "model attestation mismatch" in (result.error or "")
    assert "sonnet-5.5" in (result.error or "")


@pytest.mark.asyncio
async def test_send_prompt_induction_fires_for_review_floor() -> None:
    """Marked review prompt submits Use-lines and the packet in one message."""
    from claude_bundles.chat_context_skills import LoadedSkillsReport
    from claude_bundles.project_ask import send_prompt

    page = AsyncMock()
    composer = AsyncMock()
    submit = AsyncMock()
    report = LoadedSkillsReport(
        url="https://claude.ai/chat/x",
        skills=(
            "reasoning-posture",
            "consult-posture",
            "hypothesize-simulate",
        ),
        context_found=True,
        skills_heading_found=True,
        model_label=None,
        selectors=(),
        raw_section_text="",
    )
    text = (
        "<!--cdp-required-skills:"
        "reasoning-posture,consult-posture,hypothesize-simulate-->\n"
        "## Review packet\n"
    )
    with (
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.project_ask._submit_composer_draft",
            new=submit,
        ),
        patch(
            "claude_bundles.project_ask._insert_prompt_text",
            new=AsyncMock(return_value=([], [])),
        ),
        patch(
            "claude_bundles.skill_induction_panel.wait_for_induction_panel",
            new=AsyncMock(return_value=report),
        ),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.cowork_skill_delivery.attest_delivery_channels",
            return_value=[
                "reasoning-posture",
                "consult-posture",
                "hypothesize-simulate",
            ],
        ),
    ):
        await send_prompt(page, text)
    assert submit.await_count == 1
    draft = submit.await_args.kwargs["draft_text"]
    assert "Use the reasoning-posture skill" in draft
    assert "Use the hypothesize-simulate skill" in draft
    assert "## Review packet" in draft


_SEALED = (
    "<!--cdp-required-skills:reasoning-posture,hypothesize-simulate-->\n"
    "Question. Is the desk memo in this turn?\n"
)


def _induction_page() -> tuple[AsyncMock, AsyncMock]:
    page = AsyncMock()
    composer = AsyncMock()
    page.keyboard.insert_text = AsyncMock()
    return page, composer


def _induction_patches(page_composer, report, *, extra=()):
    composer = page_composer
    return (
        patch(
            "claude_bundles.cowork_skill_delivery.partition_cdp_skills",
            return_value=(["reasoning-posture", "hypothesize-simulate"], []),
        ),
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.project_ask._submit_composer_draft",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.project_ask._insert_prompt_text",
            new=AsyncMock(return_value=([], [])),
        ),
        patch(
            "claude_bundles.skill_induction_panel.wait_for_induction_panel",
            new=AsyncMock(return_value=report),
        ),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.cowork_skill_delivery.attest_delivery_channels",
            return_value=["reasoning-posture", "hypothesize-simulate"],
        ),
        patch(
            "claude_bundles.cowork_skill_delivery.check_delivery_channels_before_submit",
            return_value=[],
        ),
        *extra,
    )


@pytest.mark.asyncio
async def test_marked_hop_prompt_submits_use_lines_and_body_once() -> None:
    """a:37716 AC1 — one submit carries Use-lines, hop header, and birth id."""
    from claude_bundles.chat_context_skills import LoadedSkillsReport
    from claude_bundles.project_ask import send_prompt

    page, composer = _induction_page()
    report = LoadedSkillsReport(
        url="https://claude.ai/cowork/cse_x",
        skills=("reasoning-posture", "hypothesize-simulate"),
        context_found=True,
        skills_heading_found=True,
        model_label=None,
        selectors=(),
        raw_section_text="",
    )
    submit = AsyncMock()
    prompt = (
        "<!--cdp-required-skills:reasoning-posture,hypothesize-simulate-->\n"
        "# Hop on agent-bus:14863\n"
        "successor_birth_id: 98d356f4\n"
    )
    with contextlib.ExitStack() as stack:
        for ctx in _induction_patches(
            composer,
            report,
            extra=(
                patch("claude_bundles.project_ask._submit_composer_draft", new=submit),
            ),
        ):
            stack.enter_context(ctx)
        baseline = await send_prompt(page, prompt, await_induction_reply=True)
    assert baseline is None
    assert submit.await_count == 1
    draft = submit.await_args.kwargs["draft_text"]
    assert "Use the reasoning-posture skill" in draft
    assert "Use the hypothesize-simulate skill" in draft
    assert "# Hop on agent-bus:" in draft
    assert "successor_birth_id: 98d356f4" in draft


@pytest.mark.asyncio
async def test_combined_message_does_not_wait_for_induction_reply() -> None:
    """a:37716 AC2 — await_induction_reply does not harvest a second turn."""
    from claude_bundles.chat_context_skills import LoadedSkillsReport
    from claude_bundles.project_ask import project_ask_on_page, send_prompt

    page, composer = _induction_page()
    report = LoadedSkillsReport(
        url="https://claude.ai/cowork/cse_x",
        skills=("reasoning-posture", "hypothesize-simulate"),
        context_found=True,
        skills_heading_found=True,
        model_label=None,
        selectors=(),
        raw_section_text="",
    )
    capture = AsyncMock()
    with contextlib.ExitStack() as stack:
        for ctx in _induction_patches(
            composer,
            report,
            extra=(
                patch(
                    "claude_bundles.induction_reply_baseline.capture_induction_reply_baseline",
                    new=capture,
                ),
            ),
        ):
            stack.enter_context(ctx)
        baseline = await send_prompt(page, _SEALED, await_induction_reply=True)
    assert baseline is None
    capture.assert_not_awaited()

    pre_anchor = {"n": 0, "body_len": 0, "body": "", "anchor_matches": 0}
    wait = AsyncMock(
        return_value={"body": "desk answer", "body_len": 40, "n": 1, "url": page.url}
    )
    page.url = "https://claude.ai/cowork/cse_x"
    with (
        patch(
            "claude_bundles.project_ask._compose_model_selected",
            new=AsyncMock(return_value={"ok": True}),
        ),
        patch(
            "claude_bundles.project_ask.harvest_assistant",
            new=AsyncMock(return_value=pre_anchor),
        ),
        patch(
            "claude_bundles.project_ask.send_prompt",
            new=AsyncMock(return_value=None),
        ),
        patch("claude_bundles.project_ask.wait_assistant_reply", new=wait),
        patch(
            "claude_bundles.project_ask.resolve_harvest_body",
            new=AsyncMock(
                return_value=type(
                    "H",
                    (),
                    {"content": "desk answer", "provenance": None},
                )()
            ),
        ),
        patch("claude_bundles.project_ask._attest_model", return_value=None),
    ):
        result = await project_ask_on_page(
            page,
            _SEALED,
            project_uuid="019f6917-2ab2-772c-a1ec-f88434b08e32",
            delete_after=False,
            archive_path=None,
        )
    assert result.body == "desk answer"
    assert wait.await_count == 1
    wait_kwargs = wait.await_args.kwargs
    assert wait_kwargs.get("anchor") is not None
    assert wait_kwargs.get("tail_hold") is True
    assert "before" not in wait_kwargs


@pytest.mark.asyncio
async def test_unmarked_prompt_keeps_single_body_submit() -> None:
    """a:37716 AC3 — no marker: one submit, no induction panel."""
    from claude_bundles.project_ask import send_prompt

    page, composer = _induction_page()
    submit = AsyncMock()
    panel = AsyncMock()
    with (
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified",
            new=AsyncMock(),
        ),
        patch("claude_bundles.project_ask._submit_composer_draft", new=submit),
        patch(
            "claude_bundles.project_ask._insert_prompt_text",
            new=AsyncMock(return_value=([], [])),
        ),
        patch(
            "claude_bundles.skill_induction_panel.wait_for_induction_panel",
            new=panel,
        ),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
    ):
        await send_prompt(page, "plain body, no marker\n")
    assert submit.await_count == 1
    assert submit.await_args.kwargs["draft_text"] == "plain body, no marker\n"
    panel.assert_not_awaited()


@pytest.mark.asyncio
async def test_unmarked_induction_slugs_still_split_submit() -> None:
    """a:37716 AC3 — unmarked channel slugs keep the induction-then-body submits."""
    from claude_bundles.chat_context_skills import LoadedSkillsReport
    from claude_bundles.project_ask import send_prompt

    page, composer = _induction_page()
    report = LoadedSkillsReport(
        url="https://claude.ai/cowork/cse_x",
        skills=("reasoning-posture",),
        context_found=True,
        skills_heading_found=True,
        model_label=None,
        selectors=(),
        raw_section_text="",
    )
    submit = AsyncMock()
    with (
        patch(
            "claude_bundles.cowork_skill_delivery.partition_cdp_skills",
            return_value=(["reasoning-posture"], []),
        ),
        patch(
            "claude_bundles.cowork_skill_delivery.parse_cdp_sealed_skill_channels",
            return_value=(["reasoning-posture"], [], "body"),
        ),
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified",
            new=AsyncMock(),
        ),
        patch("claude_bundles.project_ask._submit_composer_draft", new=submit),
        patch(
            "claude_bundles.project_ask._insert_prompt_text",
            new=AsyncMock(return_value=([], [])),
        ),
        patch(
            "claude_bundles.skill_induction_panel.wait_for_induction_panel",
            new=AsyncMock(return_value=report),
        ),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.cowork_skill_delivery.attest_delivery_channels",
            return_value=["reasoning-posture"],
        ),
    ):
        await send_prompt(page, "/reasoning-posture\nbody")
    assert submit.await_count == 2
    assert (
        "Use the reasoning-posture skill"
        in submit.await_args_list[0].kwargs["draft_text"]
    )


@pytest.mark.asyncio
async def test_marked_empty_induction_list_is_one_body_submit() -> None:
    """a:37716 AC4 — marker with no induction slugs does not open a Use-line turn."""
    from claude_bundles.project_ask import send_prompt

    page, composer = _induction_page()
    submit = AsyncMock()
    panel = AsyncMock()
    text = "<!--cdp-required-skills:path-sim-->\ninline work\n"
    with (
        patch(
            "claude_bundles.cowork_skill_delivery.partition_cdp_skills",
            return_value=([], ["path-sim"]),
        ),
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified",
            new=AsyncMock(),
        ),
        patch("claude_bundles.project_ask._submit_composer_draft", new=submit),
        patch(
            "claude_bundles.project_ask._insert_prompt_text",
            new=AsyncMock(return_value=([], [])),
        ),
        patch(
            "claude_bundles.skill_induction_panel.wait_for_induction_panel",
            new=panel,
        ),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
    ):
        await send_prompt(page, text)
    assert submit.await_count == 1
    assert submit.await_args.kwargs["draft_text"] == text
    panel.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_prompt_returns_idle_induction_before_work_paste() -> None:
    """Marked prompts no longer idle-wait before the body (a:37267 split removed by a:37716).

    The split-turn baseline still applies to unmarked induction submits; a marked
    prompt returns None and does not capture an induction ack.
    """
    from claude_bundles.chat_context_skills import LoadedSkillsReport
    from claude_bundles.project_ask import send_prompt

    page, composer = _induction_page()
    capture = AsyncMock(
        return_value={"n": 1, "body": "There's no substantive question", "body_len": 34}
    )
    report = LoadedSkillsReport(
        url="https://claude.ai/cowork/cse_x",
        skills=("reasoning-posture", "hypothesize-simulate"),
        context_found=True,
        skills_heading_found=True,
        model_label=None,
        selectors=(),
        raw_section_text="",
    )
    with contextlib.ExitStack() as stack:
        for ctx in _induction_patches(
            composer,
            report,
            extra=(
                patch(
                    "claude_bundles.induction_reply_baseline.capture_induction_reply_baseline",
                    new=capture,
                ),
            ),
        ):
            stack.enter_context(ctx)
        baseline = await send_prompt(page, _SEALED, await_induction_reply=True)
    assert baseline is None
    capture.assert_not_awaited()


@pytest.mark.asyncio
async def test_marked_submit_falls_through_when_panel_fails_after_send() -> None:
    """Panel failure after combined submit debug-logs and records receipt (a:27142)."""
    from claude_bundles.project_ask import send_prompt

    page, composer = _induction_page()
    submit = AsyncMock()
    attest = MagicMock()
    record_receipt = AsyncMock()
    with contextlib.ExitStack() as stack:
        for ctx in _induction_patches(
            composer,
            report=AsyncMock(),
            extra=(
                patch("claude_bundles.project_ask._submit_composer_draft", new=submit),
                patch(
                    "claude_bundles.skill_induction_panel.wait_for_induction_panel",
                    new=AsyncMock(side_effect=RuntimeError("panel closed")),
                ),
                patch(
                    "claude_bundles.cowork_skill_delivery.attest_delivery_channels",
                    new=attest,
                ),
                patch(
                    "claude_bundles.cowork_skill_delivery.check_delivery_channels_before_submit",
                    return_value=[],
                ),
                patch(
                    "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
                    new=record_receipt,
                ),
            ),
        ):
            stack.enter_context(ctx)
        baseline = await send_prompt(page, _SEALED, await_induction_reply=True)
    assert baseline is None
    assert submit.await_count == 1
    draft = submit.await_args.kwargs["draft_text"]
    assert "Question. Is the desk memo" in draft
    attest.assert_not_called()
    record_receipt.assert_awaited_once()


@pytest.mark.asyncio
async def test_compose_model_selected_code_surface_rejects_cowork_project_url() -> None:
    page = MagicMock()
    page.url = "https://claude.ai/cowork/project/x"
    page.wait_for_timeout = AsyncMock()

    with (
        patch("claude_bundles.project_ask.goto_fresh_compose", new=AsyncMock()),
        patch(
            "claude_bundles.project_ask.find_composer", new=AsyncMock(return_value=None)
        ),
        patch(
            "claude_bundles.project_ask._apply_code_surface_model_picker",
            new=AsyncMock(),
        ) as picker,
    ):
        result = await _compose_model_selected(
            page,
            "opus-5",
            project_uuid="x",
            claude_surface="code",
        )

    picker.assert_not_awaited()
    assert result["ok"] is False
    assert result["error"] == "code_surface_not_on_code_page"
    assert result["url"] == page.url


@pytest.mark.asyncio
async def test_compose_model_selected_code_surface_runs_picker_on_code_url() -> None:
    page = MagicMock()
    page.url = "https://claude.ai/code/session_abc"
    page.wait_for_timeout = AsyncMock()

    with (
        patch("claude_bundles.project_ask.goto_fresh_compose", new=AsyncMock()),
        patch(
            "claude_bundles.project_ask.find_composer", new=AsyncMock(return_value=None)
        ),
        patch(
            "claude_bundles.project_ask._apply_code_surface_model_picker",
            new=AsyncMock(
                return_value={"ok": True, "step": "code_surface_model_picked"}
            ),
        ) as picker,
        patch(
            "claude_bundles.project_ask._read_code_surface_model_label",
            new=AsyncMock(return_value="Model: Opus"),
        ),
    ):
        result = await _compose_model_selected(
            page,
            "opus-5",
            compose_url="https://claude.ai/code",
            claude_surface="code",
        )

    picker.assert_awaited_once()
    assert result["ok"] is True


@pytest.mark.parametrize(
    ("page_url", "expect_picker"),
    [
        ("https://claude.ai/code", True),
        ("https://claude.ai/code/", True),
        ("https://claude.ai/code/session_x", True),
        ("https://claude.ai/code?x=1", True),
        ("https://claude.ai/codex", False),
        ("https://claude.ai/codex-promo", False),
        ("https://claude.ai/code-foo", False),
        ("https://claude.ai/cowork/new", False),
    ],
)
@pytest.mark.asyncio
async def test_compose_model_selected_code_page_url_guard(
    page_url: str, expect_picker: bool
) -> None:
    page = MagicMock()
    page.url = page_url
    page.wait_for_timeout = AsyncMock()

    with (
        patch("claude_bundles.project_ask.goto_fresh_compose", new=AsyncMock()),
        patch(
            "claude_bundles.project_ask.find_composer", new=AsyncMock(return_value=None)
        ),
        patch(
            "claude_bundles.project_ask._apply_code_surface_model_picker",
            new=AsyncMock(
                return_value={"ok": True, "step": "code_surface_model_picked"}
            ),
        ) as picker,
        patch(
            "claude_bundles.project_ask._read_code_surface_model_label",
            new=AsyncMock(return_value="Model: Opus"),
        ),
    ):
        result = await _compose_model_selected(
            page,
            "opus-5",
            compose_url="https://claude.ai/code",
            claude_surface="code",
        )

    if expect_picker:
        picker.assert_awaited_once()
        assert result["ok"] is True
    else:
        picker.assert_not_awaited()
        assert result["ok"] is False
        assert result["error"] == "code_surface_not_on_code_page"


@pytest.mark.asyncio
async def test_post_submit_attest_miss_still_harvests_archives_and_deletes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-R1: attest miss after submit → ok harvest, archive, delete — no receipt terminal."""
    from claude_bundles.cowork_skill_delivery import SkillDeliveryError
    from claude_bundles.project_ask import project_ask_on_page

    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    page = AsyncMock()
    page.url = "https://claude.ai/cowork/cse_x"
    harvested = "work reply after attest miss"
    delete_after = AsyncMock(return_value={"deleted": True})
    emit_loaded = MagicMock()

    with (
        patch(
            "claude_bundles.project_ask._compose_model_selected",
            new=AsyncMock(return_value={"ok": True}),
        ),
        patch(
            "claude_bundles.project_ask.harvest_assistant",
            new=AsyncMock(return_value={"n": 0, "body_len": 0}),
        ),
        patch(
            "claude_bundles.composer_session_skills.require_compose_surface",
        ),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=AsyncMock()),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.project_ask._submit_composer_draft",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.skill_induction_panel.wait_for_induction_panel",
            new=AsyncMock(
                return_value=type("P", (), {"skills": ["reasoning-posture"]})()
            ),
        ),
        patch(
            "claude_bundles.cowork_skill_delivery.attest_delivery_channels",
            side_effect=SkillDeliveryError("undelivered=['reasoning-posture']"),
        ),
        patch(
            "claude_bundles.skill_context_receipt.emit_skill_context_loaded",
            new=emit_loaded,
        ),
        patch(
            "claude_bundles.project_ask.wait_assistant_reply",
            new=AsyncMock(
                return_value={
                    "body": harvested,
                    "body_len": len(harvested),
                    "n": 1,
                    "url": page.url,
                }
            ),
        ),
        patch(
            "claude_bundles.project_ask.resolve_harvest_body",
            new=AsyncMock(
                return_value=type(
                    "H", (), {"content": harvested, "provenance": "chat"}
                )()
            ),
        ),
        patch("claude_bundles.project_ask._attest_model", return_value="Opus 5"),
        patch(
            "claude_bundles.project_ask.delete_chat_if_active",
            new=delete_after,
        ),
        patch.object(page, "wait_for_timeout", new=AsyncMock()),
    ):
        result = await project_ask_on_page(
            page,
            _SEALED,
            project_uuid="019f6917-2ab2-772c-a1ec-f88434b08e32",
            delete_after=True,
            archive_path=str(tmp_path / "archive.md"),
            execution_id="a" * 32,
        )

    assert result.ok is True
    assert result.error is None
    assert "skill_receipt_unverified" not in (result.error or "")
    assert result.archive_uri
    assert result.harvest_provenance == "chat"
    delete_after.assert_awaited_once()


@pytest.mark.asyncio
async def test_marked_context_rail_error_harvests_work_reply() -> None:
    from claude_bundles.chat_context_skills import (
        ChatContextSkillsError,
        LoadedSkillsReport,
    )
    from claude_bundles.project_ask import project_ask_on_page

    page, composer = _induction_page()
    page.url = "https://claude.ai/cowork/cse_x"
    report = LoadedSkillsReport(
        url=page.url,
        skills=("reasoning-posture", "hypothesize-simulate"),
        context_found=True,
        skills_heading_found=True,
        model_label=None,
        selectors=(),
        raw_section_text="",
    )
    harvested = "desk answer after rail failure"

    with contextlib.ExitStack() as stack:
        for ctx in _induction_patches(
            composer,
            report,
            extra=(
                patch(
                    "claude_bundles.context_rail_absence.recover_induction_slugs_on_rail_error",
                    return_value=None,
                ),
                patch(
                    "claude_bundles.skill_induction_panel.wait_for_induction_panel",
                    new=AsyncMock(
                        side_effect=ChatContextSkillsError("Context → Skills collapsed")
                    ),
                ),
            ),
        ):
            stack.enter_context(ctx)
        stack.enter_context(
            patch(
                "claude_bundles.project_ask._compose_model_selected",
                new=AsyncMock(return_value={"ok": True}),
            )
        )
        stack.enter_context(
            patch(
                "claude_bundles.project_ask.harvest_assistant",
                new=AsyncMock(return_value={"n": 0, "body_len": 0}),
            )
        )
        stack.enter_context(
            patch(
                "claude_bundles.project_ask.wait_assistant_reply",
                new=AsyncMock(
                    return_value={
                        "body": harvested,
                        "body_len": len(harvested),
                        "n": 1,
                        "url": page.url,
                    }
                ),
            )
        )
        stack.enter_context(
            patch(
                "claude_bundles.project_ask.resolve_harvest_body",
                new=AsyncMock(
                    return_value=type(
                        "H", (), {"content": harvested, "provenance": None}
                    )()
                ),
            )
        )
        stack.enter_context(
            patch("claude_bundles.project_ask._attest_model", return_value=None)
        )
        result = await project_ask_on_page(
            page,
            _SEALED,
            project_uuid="019f6917-2ab2-772c-a1ec-f88434b08e32",
            delete_after=False,
        )

    assert result.ok is True
    assert result.error is None
    assert result.body == harvested


@pytest.mark.asyncio
async def test_unmarked_panel_runtime_error_raises_skill_delivery_error() -> None:
    from claude_bundles.cowork_skill_delivery import SkillDeliveryError
    from claude_bundles.project_ask import send_prompt

    page, composer = _induction_page()
    submit = AsyncMock()
    with (
        patch(
            "claude_bundles.cowork_skill_delivery.partition_cdp_skills",
            return_value=(["reasoning-posture"], []),
        ),
        patch(
            "claude_bundles.cowork_skill_delivery.parse_cdp_sealed_skill_channels",
            return_value=(["reasoning-posture"], [], "work body\n"),
        ),
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified",
            new=AsyncMock(),
        ),
        patch("claude_bundles.project_ask._submit_composer_draft", new=submit),
        patch(
            "claude_bundles.skill_induction_panel.wait_for_induction_panel",
            new=AsyncMock(side_effect=RuntimeError("panel detached")),
        ),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
    ):
        with pytest.raises(SkillDeliveryError, match="panel detached"):
            await send_prompt(page, "attach channel body\n")
    assert submit.await_count == 1


@pytest.mark.asyncio
async def test_warm_followup_stale_turn1_slug_refuses_then_new_caption_passes() -> None:
    """R3 F2 e2e: project_followup_on_page snapshots before submit and refuses stale turn-1."""
    from claude_bundles.chat_context_skills import ChatContextSkillsError
    from claude_bundles.cowork_output_download import HarvestBody
    from claude_bundles.project_ask_conversation import project_followup_on_page

    prompt = "<!--cdp-required-skills:reasoning-posture-->\nFollow-up question\n"
    composer = AsyncMock()
    events: list[str] = []

    class _WarmFollowupPage:
        url = "https://claude.ai/chat/c1bb5193-9607-4b8b-81ac-5d4aeea0867c"

        def __init__(self, *, mount_new_caption_on_submit: bool) -> None:
            self._mount_new = mount_new_caption_on_submit
            self._submitted = False
            self._liveness_polls = 0
            self.keyboard = AsyncMock()

        async def wait_for_timeout(self, _ms: int) -> None:
            return None

        async def evaluate(self, js: str, spec: dict | None = None) -> dict:
            if spec is not None:
                return {
                    "found": False,
                    "aria_expanded": None,
                    "list_visible": False,
                    "clicked": False,
                }
            if "context_skills" in js:
                events.append("snapshot_before_submit")
                return {
                    "session_labels": ["Skills: reasoning-posture"],
                    "captions": [
                        {
                            "node_id": "item:turn-1",
                            "text": "Loaded the reasoning-posture skill",
                        }
                    ],
                    "context_skills": [],
                    "context_grid_read": False,
                    "context_header_found": False,
                }
            if "Session activity panel" in js:
                captions = [
                    {
                        "node_id": "item:turn-1",
                        "text": "Loaded the reasoning-posture skill",
                    }
                ]
                if self._submitted and self._mount_new:
                    captions.append(
                        {
                            "node_id": "item:turn-2",
                            "text": "Used reasoning-posture",
                        }
                    )
                return {
                    "session_labels": ["Skills: reasoning-posture"],
                    "captions": captions,
                }
            self._liveness_polls += 1
            return {
                "streaming": self._liveness_polls == 1,
                "stop": False,
                "tool_pause": False,
                "url": self.url,
            }

    async def refuse_expand(_page) -> bool:
        raise ChatContextSkillsError(
            "Context list is not on the rail \u2014 scrape refused until it is expanded"
        )

    stale_page = _WarmFollowupPage(mount_new_caption_on_submit=False)

    async def mark_submit_stale(*_a, **_kw) -> None:
        events.append("submit")
        stale_page._submitted = True

    with (
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified", new=AsyncMock()
        ),
        patch(
            "claude_bundles.project_ask._submit_composer_draft",
            side_effect=mark_submit_stale,
        ),
        patch(
            "claude_bundles.chat_context_skills.expand_context_frame",
            side_effect=refuse_expand,
        ),
        patch("claude_bundles.skill_induction_panel.emit_skill_fetch_decision"),
        patch("claude_bundles.cowork_skill_delivery.emit_skill_delivery_attested"),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.project_ask_conversation.harvest_assistant",
            new=AsyncMock(return_value={"n": 1, "body_len": 20}),
        ),
        patch(
            "claude_bundles.project_ask_conversation.wait_assistant_reply",
            new=AsyncMock(
                return_value={
                    "body": "Loaded the reasoning-posture skill.\n\nWarm reply body long enough.",
                    "url": stale_page.url,
                    "model_label": "Model: Opus 5.5 High",
                }
            ),
        ),
        patch(
            "claude_bundles.project_ask_conversation.resolve_harvest_body",
            new=AsyncMock(
                return_value=type(
                    "H",
                    (),
                    {
                        "content": "Loaded the reasoning-posture skill.\n\nWarm reply body long enough.",
                        "provenance": "chat",
                    },
                )()
            ),
        ),
        patch(
            "claude_bundles.project_ask_conversation._attest_model",
            return_value="Model: Opus 5.5 High",
        ),
    ):
        stale_res = await project_followup_on_page(
            stale_page, prompt, model="opus-5.5", project_uuid=""
        )

    assert events[:2] == ["snapshot_before_submit", "submit"]
    assert stale_res.ok is True
    assert stale_res.error is None

    fresh_page = _WarmFollowupPage(mount_new_caption_on_submit=True)

    async def mark_submit_fresh(*_a, **_kw) -> None:
        fresh_page._submitted = True

    with (
        patch("claude_bundles.composer_session_skills.require_compose_surface"),
        patch(
            "claude_bundles.project_ask.find_composer",
            new=AsyncMock(return_value=composer),
        ),
        patch(
            "claude_bundles.composer_submit.clear_composer_verified", new=AsyncMock()
        ),
        patch(
            "claude_bundles.project_ask._submit_composer_draft",
            side_effect=mark_submit_fresh,
        ),
        patch(
            "claude_bundles.chat_context_skills.expand_context_frame",
            side_effect=refuse_expand,
        ),
        patch("claude_bundles.skill_induction_panel.emit_skill_fetch_decision"),
        patch("claude_bundles.cowork_skill_delivery.emit_skill_delivery_attested"),
        patch(
            "claude_bundles.skill_context_receipt.record_post_submit_skills_receipt",
            new=AsyncMock(),
        ),
        patch(
            "claude_bundles.project_ask_conversation.harvest_assistant",
            new=AsyncMock(return_value={"n": 1, "body_len": 20}),
        ),
        patch(
            "claude_bundles.project_ask_conversation.wait_assistant_reply",
            new=AsyncMock(
                return_value={
                    "body": "Warm reply body after fresh skill caption.",
                    "url": fresh_page.url,
                    "model_label": "Model: Opus 5.5 High",
                }
            ),
        ),
        patch(
            "claude_bundles.project_ask_conversation.resolve_harvest_body",
            new=AsyncMock(
                return_value=HarvestBody(
                    content="Warm reply body after fresh skill caption.",
                    provenance="chat",
                )
            ),
        ),
        patch(
            "claude_bundles.project_ask_conversation._attest_model",
            return_value="Model: Opus 5.5 High",
        ),
    ):
        fresh_res = await project_followup_on_page(
            fresh_page, prompt, model="opus-5.5", project_uuid=""
        )

    assert fresh_res.ok is True
    assert fresh_res.error is None
