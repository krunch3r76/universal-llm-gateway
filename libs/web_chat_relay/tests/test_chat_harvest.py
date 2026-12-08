"""Offline tests for chat_harvest classifier, archive writer, grok fixtures, CLI."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest
from chat_harvest.archive import (
    ArchiveConflictError,
    ArchiveRefusalError,
    align_transcripts,
    archive_chat_transcript,
    archive_dest,
    legacy_md_dest,
)
from chat_harvest.messages import message_digest, message_index, turns_to_messages
from chat_harvest.models import (
    ChatTurn,
    ClassifyRefuse,
    classify_chat_url,
    project_messages_view,
    relay_lock_fresh,
)
from web_chat_relay import cli
from web_chat_relay.grok_session import strip_chrome

pytestmark = pytest.mark.offline

GROK_ID = "47794c69-9fcc-4481-b1a6-f6c9cbf8b768"
GROK_URL = f"https://grok.com/c/{GROK_ID}"


@pytest.mark.parametrize(
    ("url", "site", "expected_site", "expected_id", "code"),
    [
        (GROK_URL, None, "grok", GROK_ID, None),
        ("https://www.grok.com/c/abc-123", None, "grok", "abc-123", None),
        ("https://grok.com/", None, "grok", "", None),
        ("https://grok.com/settings", None, None, None, "unknown_grok_path"),
        ("https://claude.ai/chat/thread-uuid", None, "claude", "thread-uuid", None),
        ("https://claude.ai/new", None, "claude", "", None),
        ("https://claude.ai/new?foo=1", None, "claude", "", None),
        (
            "https://claude.ai/cowork/cse_abc123",
            None,
            None,
            None,
            "use_cse_session",
        ),
        (
            "https://claude.ai/Cowork/CSE_abc123",
            None,
            None,
            None,
            "use_cse_session",
        ),
        ("https://claude.ai/code", None, "claude", "", None),
        (
            "https://claude.ai/code/session_abc123",
            None,
            "claude",
            "abc123",
            None,
        ),
        (
            "https://claude.ai/code/session/abc123",
            None,
            "claude",
            "abc123",
            None,
        ),
        ("https://example.com/chat/x", None, None, None, "unsupported_site"),
        (GROK_URL, "claude", None, None, "site_mismatch"),
        ("", None, None, None, "url_required"),
    ],
)
def test_classify_chat_url_table(
    url: str,
    site: str | None,
    expected_site: str | None,
    expected_id: str | None,
    code: str | None,
) -> None:
    result = classify_chat_url(url, site=site)
    if code is not None:
        assert isinstance(result, ClassifyRefuse)
        assert result.code == code
        return
    assert result.ok is True
    assert result.site == expected_site
    assert result.conversation_id == expected_id
    assert result.url_kind == "conversation"


def test_writer_first_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    turns = [
        ChatTurn(author="user", ordinal=1, text="hello", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="hi", source="dom"),
    ]
    uri, sha, alignment = archive_chat_transcript(
        "grok",
        GROK_ID,
        GROK_URL,
        turns,
        harvested_at="2026-08-25T12:00:00+00:00",
        streaming=False,
    )
    dest = archive_dest("grok", GROK_ID)
    assert dest.is_file()
    raw = dest.read_bytes()
    payload = json.loads(raw.decode("utf-8"))
    assert payload["schema"] == "ulg.continuity.messages/1"
    assert len(payload["messages"]) == 2
    assert payload["messages"][0]["role"] == "user"
    assert payload["messages"][1]["role"] == "assistant"
    assert uri.endswith(".messages.json")
    assert uri.startswith("cortex://notes/system/threads/chat-harvest-grok-")
    assert sha == hashlib.sha256(raw).hexdigest()
    assert alignment == "first_write"


def test_writer_extension_reharvest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    first = [
        ChatTurn(author="user", ordinal=1, text="one", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="two", source="dom"),
    ]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, first, harvested_at="t1")
    extended = first + [
        ChatTurn(author="user", ordinal=3, text="three", source="dom"),
    ]
    uri, sha, _alignment = archive_chat_transcript(
        "grok", GROK_ID, GROK_URL, extended, harvested_at="t2"
    )
    payload = json.loads(archive_dest("grok", GROK_ID).read_text(encoding="utf-8"))
    assert len(payload["messages"]) == 3
    assert payload["messages"][-1]["content"] == "three"
    assert uri.endswith(".messages.json")
    assert len(sha) == 64


def test_writer_conflict_on_divergent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    first = [
        ChatTurn(author="user", ordinal=1, text="alpha", source="dom"),
    ]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, first, harvested_at="t1")
    changed = [
        ChatTurn(author="user", ordinal=1, text="beta", source="dom"),
    ]
    with pytest.raises(ArchiveConflictError) as exc_info:
        archive_chat_transcript("grok", GROK_ID, GROK_URL, changed, harvested_at="t2")
    assert exc_info.value.detail.ordinal == 1
    assert exc_info.value.detail.existing_digest != exc_info.value.detail.new_digest


def test_writer_supersede_moves_existing_to_v2_and_writes_canonical(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    turns = [ChatTurn(author="user", ordinal=1, text="x", source="dom")]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, turns, harvested_at="t1")
    uri, _sha, _alignment = archive_chat_transcript(
        "grok",
        GROK_ID,
        GROK_URL,
        [ChatTurn(author="user", ordinal=1, text="y", source="dom")],
        harvested_at="t2",
        supersede=True,
    )
    canonical = archive_dest("grok", GROK_ID)
    v2 = archive_dest("grok", GROK_ID, version=2)
    assert canonical.is_file()
    assert v2.is_file()
    canonical_payload = json.loads(canonical.read_text(encoding="utf-8"))
    v2_payload = json.loads(v2.read_text(encoding="utf-8"))
    assert canonical_payload["messages"][0]["content"] == "y"
    assert v2_payload["messages"][0]["content"] == "x"
    assert uri == f"cortex://{canonical.relative_to(tmp_path).as_posix()}"


def test_writer_empty_id_does_not_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    with pytest.raises(ValueError, match="non-empty"):
        archive_chat_transcript("grok", "", "https://grok.com/", [], harvested_at="t")


def test_truncated_view_does_not_cap_stored_messages() -> None:
    messages = [
        {"role": "user", "content": f"t{i}", "turn_index": i} for i in range(1, 21)
    ]
    view, truncated = project_messages_view(messages, include_turns="range", limit=5)
    assert len(view) == 5
    assert truncated is True
    assert len(messages) == 20


def test_message_digest_equivalence_for_heading_in_body() -> None:
    body_with_heading = "## Turn 99 — user\nnested heading in body"
    plain = "plain body"
    assert message_digest(body_with_heading) != message_digest(plain)
    rows_a = message_index(
        [{"role": "user", "content": body_with_heading, "turn_index": 1}]
    )
    rows_b = message_index(
        [{"role": "user", "content": body_with_heading, "turn_index": 1}]
    )
    assert rows_a == rows_b


def test_grok_fixture_user_assistant_ordinals() -> None:
    raw_turns = [
        {"author": "user", "ordinal": 1, "text": "question"},
        {"author": "assistant", "ordinal": 2, "text": "Worked for 3s\n\nanswer"},
    ]
    from chat_harvest.grok_adapter import _turns_from_dom

    turns = _turns_from_dom(raw_turns)
    assert turns[0].author == "user"
    assert turns[0].ordinal == 1
    assert turns[1].author == "assistant"
    assert turns[1].ordinal == 2
    assert turns[1].text == strip_chrome("Worked for 3s\n\nanswer")


def test_legacy_md_import_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    cid = "47794c69-9fc"
    legacy = legacy_md_dest("grok", cid)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        "# Chat harvest — grok\n\n"
        "- site: `grok`\n"
        f"- conversation_id: `{cid}`\n"
        f"- url: `{GROK_URL}`\n"
        "- harvested_at: `t0`\n"
        "- turn_count: `2`\n"
        "- streaming_at_harvest: `false`\n\n"
        '<!-- chat-harvest-index {"turns":[[1,"user","abc"],[2,"assistant","def"]]} -->\n\n'
        "## Turn 1 — user\nhello\n\n"
        "## Turn 2 — assistant\nhi\n",
        encoding="utf-8",
    )
    turns = [
        ChatTurn(author="user", ordinal=1, text="hello", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="hi", source="dom"),
    ]
    _uri, _sha, alignment = archive_chat_transcript(
        "grok", cid, GROK_URL, turns, harvested_at="t1"
    )
    assert alignment == "identical"
    json_dest = archive_dest("grok", cid)
    assert json_dest.is_file()
    assert legacy.read_text(encoding="utf-8").startswith("# Chat harvest")
    legacy.write_text("mutated legacy md", encoding="utf-8")
    _uri2, _sha2, alignment2 = archive_chat_transcript(
        "grok", cid, GROK_URL, turns, harvested_at="t2"
    )
    assert alignment2 == "identical"
    assert legacy.read_text(encoding="utf-8") == "mutated legacy md"


BODY_A = (
    "Five scopes queried, all returned — no nulls.\n\nScope\tQuery\tYield\n…BODY-A…"
)
BODY_B = "It failed. Nothing was produced.\n\n…BODY-B…"


def test_claude_badge_lead_matches_clean_lead_message_digest() -> None:
    """Badge-prefixed assistant msg1 normalizes to the same digest as clean msg1."""
    from chat_harvest.claude_chat_adapter import _turns_from_dom

    clean_turns = _turns_from_dom(
        [{"author": "assistant", "ordinal": 1, "text": BODY_A}]
    )
    badge_turns = _turns_from_dom(
        [
            {
                "author": "assistant",
                "ordinal": 1,
                "text": (
                    "Used 5 tools\n"
                    "Used toys integration\n"
                    "\ue02a\n"
                    "Used toys integration\n\n"
                    f"{BODY_A}"
                ),
            }
        ]
    )
    clean_messages = turns_to_messages(clean_turns)
    badge_messages = turns_to_messages(badge_turns)
    assert clean_messages == badge_messages
    assert message_digest(clean_messages[0]["content"]) == message_digest(
        badge_messages[0]["content"]
    )


def test_specimen_13c8eb61_collapses_to_logical_dialogue() -> None:
    from chat_harvest.claude_chat_adapter import _turns_from_dom

    rows = [
        {
            "author": "assistant",
            "ordinal": 1,
            "text": (
                "Claude responded: Five scopes queried, all returned — no nulls.\n"
                "Used toys integration\n\nUsed toys integration\n\n"
                f"{BODY_A}"
            ),
        },
        {
            "author": "assistant",
            "ordinal": 2,
            "text": BODY_A,
        },
        {"author": "user", "ordinal": 3, "text": "status?"},
        {
            "author": "assistant",
            "ordinal": 4,
            "text": (
                "Claude responded: It failed.\n"
                "Used toys integration\n\nUsed toys integration\n\n"
                f"{BODY_B}"
            ),
        },
        {"author": "assistant", "ordinal": 5, "text": BODY_B},
    ]
    turns = _turns_from_dom(rows)
    messages = turns_to_messages(turns)
    assert messages == [
        {"role": "assistant", "content": BODY_A, "turn_index": 1},
        {"role": "user", "content": "status?", "turn_index": 2},
        {"role": "assistant", "content": BODY_B, "turn_index": 2},
    ]
    assert max(m["turn_index"] for m in messages) == 2
    assert len(messages) == 3


def test_identical_reharvest_does_not_rewrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    turns = [
        ChatTurn(author="user", ordinal=1, text="hello", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="world", source="dom"),
    ]
    _uri1, sha1, _alignment1 = archive_chat_transcript(
        "grok", GROK_ID, GROK_URL, turns, harvested_at="t1"
    )
    dest = archive_dest("grok", GROK_ID)
    mtime_before = dest.stat().st_mtime
    body_before = dest.read_bytes()
    _uri2, sha2, alignment2 = archive_chat_transcript(
        "grok", GROK_ID, GROK_URL, turns, harvested_at="t2"
    )
    assert sha1 == sha2
    assert alignment2 == "identical"
    assert dest.read_bytes() == body_before
    assert dest.stat().st_mtime == mtime_before


def test_narrower_capture_does_not_overwrite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    full = [
        ChatTurn(author="user", ordinal=1, text="one", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="two", source="dom"),
        ChatTurn(author="user", ordinal=3, text="three", source="dom"),
    ]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, full, harvested_at="t1")
    partial = full[:2]
    with pytest.raises(ArchiveRefusalError) as exc_info:
        archive_chat_transcript("grok", GROK_ID, GROK_URL, partial, harvested_at="t2")
    assert exc_info.value.code == "narrower_capture"
    payload = json.loads(archive_dest("grok", GROK_ID).read_text(encoding="utf-8"))
    assert len(payload["messages"]) == 3


def test_head_extension_refuses_no_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    existing = [
        ChatTurn(author="user", ordinal=3, text="mid", source="dom"),
        ChatTurn(author="assistant", ordinal=4, text="reply", source="dom"),
    ]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, existing, harvested_at="t1")
    extended = [
        ChatTurn(author="user", ordinal=1, text="early", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="early-reply", source="dom"),
        ChatTurn(author="user", ordinal=3, text="mid", source="dom"),
        ChatTurn(author="assistant", ordinal=4, text="reply", source="dom"),
    ]
    with pytest.raises(ArchiveRefusalError) as exc_info:
        archive_chat_transcript("grok", GROK_ID, GROK_URL, extended, harvested_at="t2")
    assert exc_info.value.code == "head_extension"
    payload = json.loads(archive_dest("grok", GROK_ID).read_text(encoding="utf-8"))
    assert payload["messages"][0]["content"] == "mid"
    assert all(m["content"] != "early" for m in payload["messages"])


def test_window_slide_refuses_with_overlap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    existing = [
        ChatTurn(author="user", ordinal=1, text="t1", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="t2", source="dom"),
        ChatTurn(author="user", ordinal=3, text="t3", source="dom"),
    ]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, existing, harvested_at="t1")
    slid = [
        ChatTurn(author="assistant", ordinal=1, text="t2", source="dom"),
        ChatTurn(author="user", ordinal=2, text="t3", source="dom"),
        ChatTurn(author="assistant", ordinal=3, text="t4", source="dom"),
    ]
    with pytest.raises(ArchiveRefusalError) as exc_info:
        archive_chat_transcript("grok", GROK_ID, GROK_URL, slid, harvested_at="t2")
    assert exc_info.value.code == "window_slide"
    assert "overlap=1" in exc_info.value.reason


def test_chrome_doubled_leading_line_stripped() -> None:
    from chat_harvest.claude_chat_adapter import _strip_claude_dom_chrome

    raw = (
        "Viewed a file, used toys integration\n\n"
        "Viewed a file, used toys integration\n\n"
        "Yes, two places."
    )
    assert _strip_claude_dom_chrome(raw) == "Yes, two places."


def test_chrome_doubled_with_icon_glyph_stripped() -> None:
    from chat_harvest.claude_chat_adapter import _strip_claude_dom_chrome

    raw = (
        "Viewed a file, used toys integration\n"
        "\ue02a\n"
        "Viewed a file, used toys integration\n\n"
        "Yes, two places."
    )
    assert _strip_claude_dom_chrome(raw) == "Yes, two places."


def test_chrome_searched_web_icon_glyph_stripped() -> None:
    from chat_harvest.claude_chat_adapter import _strip_claude_dom_chrome

    raw = "Searched the web\n\ue027\nSearched the web\n\nProbably not off the shelf."
    assert _strip_claude_dom_chrome(raw) == "Probably not off the shelf."


def test_chrome_thought_for_duration_stripped() -> None:
    from chat_harvest.claude_chat_adapter import _strip_claude_dom_chrome

    raw = "Thought for 18s\n\nThought for 18s\n\nbody"
    assert _strip_claude_dom_chrome(raw) == "body"


def test_divergent_conflict_reports_first_ordinal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    first = [
        ChatTurn(author="user", ordinal=1, text="alpha", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="two", source="dom"),
    ]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, first, harvested_at="t1")
    changed = [
        ChatTurn(author="user", ordinal=1, text="alpha", source="dom"),
        ChatTurn(author="assistant", ordinal=2, text="changed", source="dom"),
    ]
    with pytest.raises(ArchiveConflictError) as exc_info:
        archive_chat_transcript("grok", GROK_ID, GROK_URL, changed, harvested_at="t2")
    detail = exc_info.value.detail
    assert detail.ordinal == 2
    assert detail.existing_snippet
    assert detail.new_snippet
    assert detail.existing_digest != detail.new_digest


@pytest.mark.asyncio
async def test_conflict_emits_event_with_ordinal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    turns = [ChatTurn(author="user", ordinal=1, text="stored", source="dom")]
    archive_chat_transcript("grok", GROK_ID, GROK_URL, turns, harvested_at="t1")

    emitted: list[dict] = []

    def _capture(event) -> None:  # noqa: ANN001
        emitted.append(dict(event.payload))

    monkeypatch.setattr("cdp_ask.chat_session_harvest.emit", _capture)

    evaluate_result = {
        "login_wall": False,
        "streaming": False,
        "turns": [{"author": "user", "ordinal": 1, "text": "different"}],
    }

    class _FakePw:
        async def stop(self) -> None:
            return None

    class _FakePage:
        async def evaluate(self, _js):  # noqa: ANN001
            return evaluate_result

    async def _fake_attach(**_kwargs):
        return _FakePw(), object(), object(), _FakePage()

    async def _noop_scroll(_page, **_kw) -> None:
        return None

    monkeypatch.setattr(
        "chat_harvest.grok_adapter.grok_session.attach_grok_page",
        _fake_attach,
    )
    monkeypatch.setattr(
        "chat_harvest.grok_adapter.scroll_stabilize",
        _noop_scroll,
    )

    from cdp_ask.chat_session_harvest import execute_harvest
    from cdp_ask.chat_session_models import ChatHarvestRequest

    result = await execute_harvest(
        ChatHarvestRequest(url=GROK_URL, site="grok", cdp_url="http://127.0.0.1:9222")
    )
    assert result.outcome == "archive_conflict"
    assert result.conflict is not None
    assert result.conflict.ordinal == 1
    assert emitted
    assert emitted[0]["conflict_ordinal"] == 1
    assert emitted[0]["outcome"] == "archive_conflict"
    assert "snippet" not in emitted[0]
    assert "existing_digest" not in emitted[0]


def test_conflict_event_carries_no_snippet() -> None:
    """M2 D6 — conversation text must not enter Event Service payloads."""
    from cdp_ask.chat_session_events import mcp_chat_session_harvested

    event = mcp_chat_session_harvested(
        site="grok",
        conversation_id=GROK_ID,
        outcome="archive_conflict",
        turn_count=1,
        conflict_ordinal=1,
        code="archive_conflict",
    )
    payload = dict(event.payload)
    forbidden = {
        "snippet",
        "existing_snippet",
        "new_snippet",
        "existing_digest",
        "new_digest",
    }
    assert forbidden.isdisjoint(payload.keys())
    assert payload.get("conflict_ordinal") == 1


def test_align_transcripts_enum_cases() -> None:
    existing = message_index([{"role": "user", "content": "a", "turn_index": 1}])
    identical_msgs = [{"role": "user", "content": "a", "turn_index": 1}]
    assert (
        align_transcripts(existing, message_index(identical_msgs)).value == "identical"
    )

    extension_msgs = identical_msgs + [
        {"role": "assistant", "content": "b", "turn_index": 1}
    ]
    assert (
        align_transcripts(existing, message_index(extension_msgs)).value == "extension"
    )

    assert (
        align_transcripts(
            message_index(extension_msgs), message_index(identical_msgs)
        ).value
        == "window"
    )


def test_cli_harvest_json_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_harvest(**_kwargs):
        from chat_harvest.models import ChatHarvestResponse

        return ChatHarvestResponse(
            outcome="harvested",
            site="grok",
            conversation_id=GROK_ID,
            url=GROK_URL,
            archive_uri="cortex://notes/system/threads/x.messages.json",
            archive_sha256="abc",
            turn_count=2,
        )

    monkeypatch.setattr(cli, "execute_grok_harvest", fake_harvest)
    rc = cli.main(["--harvest", "--grok-url", GROK_URL])
    assert rc == 0


def test_cli_harvest_json_lacks_last_assistant(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_harvest(**_kwargs):
        from chat_harvest.models import ChatHarvestResponse

        return ChatHarvestResponse(
            outcome="harvested",
            site="grok",
            conversation_id=GROK_ID,
            url=GROK_URL,
            archive_uri="cortex://notes/system/threads/x.messages.json",
            archive_sha256="abc",
            turn_count=2,
        )

    monkeypatch.setattr(cli, "execute_grok_harvest", fake_harvest)
    cli.main(["--harvest", "--grok-url", GROK_URL])
    payload = json.loads(capsys.readouterr().out)
    assert payload["archive_uri"]
    assert payload["archive_sha256"]
    assert "last_assistant" not in payload


def test_cli_no_out_index_status_flags() -> None:
    parser = cli._parser()
    flags = {a.dest for a in parser._actions if a.dest != "help"}
    assert "out" not in flags
    assert "index" not in flags
    assert "status" not in flags


def test_relay_lock_fresh(tmp_path: Path) -> None:
    import time

    state = tmp_path / "state.json"
    assert not relay_lock_fresh(state)
    state.write_text(
        json.dumps({"updated_at": time.time() - 200}),
        encoding="utf-8",
    )
    assert not relay_lock_fresh(state)
    state.write_text(json.dumps({"updated_at": time.time() - 5}), encoding="utf-8")
    assert relay_lock_fresh(state)


CLAUDE_ID = "thread-uuid"
CLAUDE_URL = f"https://claude.ai/chat/{CLAUDE_ID}"
CSE_URL = "https://claude.ai/cowork/cse_abc123"


class _FakeClaudePage:
    def __init__(
        self,
        *,
        url: str,
        evaluate_result: dict | None = None,
        evaluate_sequence: list[dict] | None = None,
    ) -> None:
        self.url = url
        self._evaluate_result = evaluate_result or {}
        self._evaluate_sequence = list(evaluate_sequence or [])
        self.keyboard = _FakeKeyboard()
        self.closed = False
        self.brought_to_front = False

    async def bring_to_front(self) -> None:
        self.brought_to_front = True
        return None

    async def evaluate(self, _js, _arg=None) -> dict:  # noqa: ANN001
        if self._evaluate_sequence:
            result = dict(self._evaluate_sequence.pop(0))
        else:
            result = dict(self._evaluate_result)
        result.setdefault("url", self.url)
        return result

    async def goto(self, url: str, *, wait_until: str = "") -> None:  # noqa: ARG002
        self.url = url

    async def close(self) -> None:
        self.closed = True

    async def wait_for_timeout(self, _ms: int) -> None:
        return None

    def get_by_role(self, _role: str, *, name=None):  # noqa: ANN001
        return _FakeLocator(visible=True)


class _FakeKeyboard:
    def __init__(self) -> None:
        self.inserted: list[str] = []

    async def insert_text(self, text: str) -> None:
        self.inserted.append(text)


class _FakeLocator:
    def __init__(self, *, visible: bool) -> None:
        self._visible = visible

    async def count(self) -> int:
        return 1

    def nth(self, _index: int) -> _FakeLocator:
        return self

    async def is_visible(self) -> bool:
        return self._visible

    async def click(self, *, force: bool = False) -> None:  # noqa: ARG002
        return None


class _FakeComposer:
    async def click(self, *, force: bool = False) -> None:  # noqa: ARG002
        return None

    async def evaluate(self, _script: str) -> dict:
        """Match ``read_composer_draft`` contract after paste clears composer."""
        return {"ok": True, "text": "", "len": 0}


class _FakeContext:
    def __init__(
        self,
        pages: list[_FakeClaudePage],
        *,
        new_page_result: dict | None = None,
    ) -> None:
        self.pages = pages
        self._new_page_result = new_page_result

    async def new_page(self) -> _FakeClaudePage:
        if self._new_page_result is not None:
            page = _FakeClaudePage(
                url=self._new_page_result.get("url", CLAUDE_URL),
                evaluate_result=self._new_page_result.get("evaluate_result"),
                evaluate_sequence=self._new_page_result.get("evaluate_sequence"),
            )
        else:
            page = _FakeClaudePage(url="https://claude.ai/new")
        self.pages.append(page)
        return page


class _FakePlaywright:
    async def stop(self) -> None:
        return None


@pytest.mark.asyncio
async def test_claude_harvest_cse_url_refuses_without_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fail_connect(_cdp_url: str):
        raise AssertionError("connect_cdp must not be called for cse_ URLs")

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fail_connect,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CSE_URL,
        site="claude",
        conversation_id="abc123",
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "refused"
    assert result.code == "use_cse_session"


PROJECT_URL = "https://claude.ai/code/project/chan_abc"
THREAD_PROJECT_URL = "https://claude.ai/code/project/chan_abc?thread=cmsg_x"


@pytest.mark.parametrize(
    ("url", "project_id", "thread_id", "conversation_id", "canonical"),
    [
        (
            PROJECT_URL,
            "chan_abc",
            None,
            "chan_abc",
            "https://claude.ai/code/project/chan_abc",
        ),
        (
            THREAD_PROJECT_URL,
            "chan_abc",
            "cmsg_x",
            "chan_abc/cmsg_x",
            THREAD_PROJECT_URL,
        ),
        (
            "https://claude.ai/code/project/chan_abc?foo=1&thread=cmsg_x#frag",
            "chan_abc",
            "cmsg_x",
            "chan_abc/cmsg_x",
            "https://claude.ai/code/project/chan_abc?thread=cmsg_x",
        ),
        (
            "https://claude.ai/code/project/chan_abc/",
            "chan_abc",
            None,
            "chan_abc",
            "https://claude.ai/code/project/chan_abc",
        ),
        (
            "https://www.claude.ai/code/project/chan_abc",
            "chan_abc",
            None,
            "chan_abc",
            "https://claude.ai/code/project/chan_abc",
        ),
    ],
)
def test_classify_claude_code_project_ok(
    url: str,
    project_id: str,
    thread_id: str | None,
    conversation_id: str,
    canonical: str,
) -> None:
    result = classify_chat_url(url)
    assert result.ok is True
    assert result.url_kind == "claude_code_project"
    assert result.project_id == project_id
    assert result.thread_id == thread_id
    assert result.conversation_id == conversation_id
    assert result.url == canonical


@pytest.mark.parametrize(
    "url",
    [
        "https://claude.ai/code/project",
        "https://claude.ai/code/project/chan_",
        "https://claude.ai/code/project/abc",
        "https://claude.ai/code/project/chan_abc/extra",
        "https://claude.ai/code/project/chan_abc?thread=cmsg_a&thread=cmsg_b",
        "https://claude.ai/code/project/chan_abc?thread=bogus",
        "https://claude.ai/code/project/chan_abc?thread=",
    ],
)
def test_classify_claude_code_project_refuse(url: str) -> None:
    result = classify_chat_url(url)
    assert isinstance(result, ClassifyRefuse)
    assert result.code == "invalid_claude_code_project_path"


@pytest.mark.asyncio
async def test_harvest_claude_code_project_refuses_without_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fail_connect(_cdp_url: str):
        raise AssertionError("connect_cdp must not be called for project URLs")

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fail_connect,
    )
    from cdp_ask.chat_session_harvest import execute_harvest
    from cdp_ask.chat_session_models import ChatHarvestRequest

    result = await execute_harvest(ChatHarvestRequest(url=PROJECT_URL))
    assert result.outcome == "refused"
    assert result.code == "claude_code_project_harvest_unsupported"


@pytest.mark.asyncio
async def test_probe_claude_code_project_no_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.chat_session_harvest import execute_probe
    from cdp_ask.chat_session_models import ChatHarvestRequest
    from chat_harvest.readonly_cdp import set_open_connection

    thread_page = "https://claude.ai/code/project/chan_abc?thread=cmsg_x"

    async def _fail_connect(_cdp_url: str):
        raise AssertionError("connect_cdp must not run for project probe")

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fail_connect,
    )
    set_open_connection(
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no socket"))
    )
    recorded: list[int] = []

    class _FakeReadonlyCDP:
        def __init__(self, _base: str) -> None:
            pass

        def list_page_targets(self) -> list[dict[str, str]]:
            recorded.append(threading.get_ident())
            return [{"type": "page", "url": thread_page}]

    monkeypatch.setattr(
        "cdp_ask.chat_session_harvest.ReadonlyCDP",
        _FakeReadonlyCDP,
    )
    try:
        threaded = await execute_probe(
            ChatHarvestRequest(url=THREAD_PROJECT_URL, cdp_url="http://127.0.0.1:9222")
        )
        assert threaded.outcome == "harvested"
        assert threaded.tab_present is True

        unthreaded = await execute_probe(
            ChatHarvestRequest(url=PROJECT_URL, cdp_url="http://127.0.0.1:9222")
        )
        assert unthreaded.outcome == "no_tab"
        assert unthreaded.tab_present is False
        assert recorded and recorded[0] != threading.get_ident()
    finally:
        set_open_connection(None)


@pytest.mark.asyncio
async def test_probe_claude_code_project_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.chat_session_harvest import execute_probe
    from cdp_ask.chat_session_models import ChatHarvestRequest
    from chat_harvest.readonly_cdp import set_open_connection

    set_open_connection(
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no socket"))
    )

    class _FakeReadonlyCDP:
        def __init__(self, _base: str) -> None:
            pass

        def list_page_targets(self) -> list[dict[str, str]]:
            raise OSError("cdp down")

    monkeypatch.setattr(
        "cdp_ask.chat_session_harvest.ReadonlyCDP",
        _FakeReadonlyCDP,
    )
    try:
        result = await execute_probe(
            ChatHarvestRequest(url=PROJECT_URL, cdp_url="http://127.0.0.1:9222")
        )
        assert result.outcome == "unreachable"
        assert result.tab_present is None
        dumped = result.model_dump(exclude_none=True)
        assert dumped["code"] == "unreachable"
        for key in (
            "turn_count",
            "message_count",
            "messages",
            "streaming",
            "truncated",
        ):
            assert key not in dumped
    finally:
        set_open_connection(None)


@pytest.mark.asyncio
async def test_probe_claude_code_project_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.chat_session_harvest import execute_probe
    from cdp_ask.chat_session_models import ChatHarvestRequest

    class _FakeReadonlyCDP:
        def __init__(self, _base: str) -> None:
            pass

        def list_page_targets(self) -> list[dict[str, str]]:
            return [
                {"type": "page", "id": "a", "url": PROJECT_URL, "title": "one"},
                {"type": "page", "id": "b", "url": PROJECT_URL, "title": "two"},
            ]

    monkeypatch.setattr(
        "cdp_ask.chat_session_harvest.ReadonlyCDP",
        _FakeReadonlyCDP,
    )
    result = await execute_probe(
        ChatHarvestRequest(url=PROJECT_URL, cdp_url="http://127.0.0.1:9343")
    )
    assert result.outcome == "refused"
    assert result.code == "ambiguous"
    assert result.binding is not None
    assert result.binding["house"]["display"] == ":13"
    assert len(result.binding["tabs"]) == 2


@pytest.mark.asyncio
async def test_probe_claude_code_project_invalid_cdp_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.chat_session_harvest import execute_probe
    from cdp_ask.chat_session_models import ChatHarvestRequest

    constructed = 0

    class _FakeReadonlyCDP:
        def __init__(self, _base: str) -> None:
            nonlocal constructed
            constructed += 1

        def list_page_targets(self) -> list[dict[str, str]]:
            raise AssertionError("must not list tabs")

    monkeypatch.setattr(
        "cdp_ask.chat_session_harvest.ReadonlyCDP",
        _FakeReadonlyCDP,
    )
    result = await execute_probe(
        ChatHarvestRequest(
            url=PROJECT_URL,
            cdp_url="http://10.0.0.5:9222",
        )
    )
    assert result.outcome == "refused"
    assert result.code == "invalid_cdp_url"
    assert constructed == 0


@pytest.mark.asyncio
async def test_paste_claude_code_project_refuses_before_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cdp_ask.chat_session_models import ChatPasteRequest
    from cdp_ask.chat_session_paste import execute_paste

    async def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("execute_claude_paste must not run")

    monkeypatch.setattr(
        "cdp_ask.chat_session_paste.execute_claude_paste",
        _boom,
    )
    req = ChatPasteRequest.model_construct(
        url=PROJECT_URL,
        grant=None,
        prompt_text="x",
    )
    result = await execute_paste(req)
    assert result.ok is False
    assert result.code == "claude_code_project_paste_unsupported"


@pytest.mark.asyncio
async def test_observe_claude_code_project_composite_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project observe stays on the read-only reader and keeps the composite id.

    Generic DOM observation would wait on chat-turn selectors and can open a
    tab. This path must not enter it.
    """
    from cdp_ask.chat_session_observe import execute_observe
    from chat_harvest.dom_observation_request import ChatObserveRequest

    captured: dict[str, object] = {}
    emit_calls: list[dict[str, object]] = []

    def _fake_read(classified: object, cdp_url: str) -> dict[str, object]:
        captured["conversation_id"] = classified.conversation_id
        captured["url"] = classified.url
        captured["cdp_url"] = cdp_url
        return {
            "outcome": "observed",
            "conversation_id": classified.conversation_id,
            "opened_on_demand": False,
            "observation": {"looked": True, "counts": {"returned": 0}},
        }

    def _generic(**_kwargs: object) -> dict[str, object]:
        raise AssertionError("generic observation must not run")

    def _record_emit(result: dict[str, object]) -> None:
        emit_calls.append(dict(result))

    monkeypatch.setattr(
        "cdp_ask.code_project_read.read_code_project",
        _fake_read,
    )
    monkeypatch.setattr(
        "cdp_ask.chat_session_observe.run_dom_observation",
        _generic,
    )
    monkeypatch.setattr(
        "cdp_ask.chat_session_observe._emit_observed",
        _record_emit,
    )
    url = "https://claude.ai/code/project/chan_abc?thread=cmsg_x&extra=1"
    result, refuse = await execute_observe(
        ChatObserveRequest(
            url=url,
            match_terms=["zz"],
            open_on_demand=True,
        )
    )
    assert refuse is None
    assert result is not None
    assert result["opened_on_demand"] is False
    assert captured["conversation_id"] == "chan_abc/cmsg_x"
    assert captured["url"] == THREAD_PROJECT_URL
    assert len(emit_calls) == 1
    assert emit_calls[0]["conversation_id"] == "chan_abc/cmsg_x"


def test_claude_turns_from_dom_strip_thinking_prefix() -> None:
    from chat_harvest.claude_chat_adapter import _turns_from_dom

    raw_turns = [
        {"author": "user", "ordinal": 1, "text": "question"},
        {
            "author": "assistant",
            "ordinal": 2,
            "text": "Thought for 2s\n\nWorked for 3s\n\nanswer",
        },
    ]
    turns = _turns_from_dom(raw_turns)
    assert turns[0].author == "user"
    assert turns[0].ordinal == 1
    assert turns[1].author == "assistant"
    assert turns[1].ordinal == 2
    assert turns[1].text == "Worked for 3s\n\nanswer"


@pytest.mark.asyncio
async def test_claude_harvest_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    evaluate_result = {
        "login_wall": False,
        "streaming": False,
        "turns": [
            {"author": "user", "ordinal": 1, "text": "hello"},
            {"author": "assistant", "ordinal": 2, "text": "hi there"},
        ],
    }
    page = _FakeClaudePage(url=CLAUDE_URL, evaluate_result=evaluate_result)
    context = _FakeContext([page])
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, page

    async def _noop_scroll(_page, **_kwargs) -> None:
        return None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.scroll_stabilize",
        _noop_scroll,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "harvested"
    assert result.conversation_id == CLAUDE_ID
    assert result.archive_uri
    assert result.archive_sha256
    assert result.turn_count == 1
    assert result.message_count == 2


@pytest.mark.asyncio
async def test_claude_harvest_cse_only_tabs_opens_instead_of_refuses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    evaluate_result = {
        "login_wall": False,
        "streaming": False,
        "turns": [
            {"author": "user", "ordinal": 1, "text": "hello"},
            {"author": "assistant", "ordinal": 2, "text": "hi"},
        ],
    }
    cse_page = _FakeClaudePage(url=CSE_URL)
    context = _FakeContext(
        [cse_page], new_page_result={"evaluate_result": evaluate_result}
    )
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, cse_page

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "harvested"
    assert result.opened_on_demand is True
    assert result.turn_count == 1
    assert result.message_count == 2
    minted = [p for p in context.pages if p.url == CLAUDE_URL]
    assert len(minted) == 1
    assert minted[0].closed is True


@pytest.mark.asyncio
async def test_claude_harvest_opens_on_demand_when_no_tab(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    other = _FakeClaudePage(url="https://claude.ai/chat/other-id")
    evaluate_result = {
        "login_wall": False,
        "streaming": False,
        "turns": [
            {"author": "user", "ordinal": 1, "text": "q"},
            {"author": "assistant", "ordinal": 2, "text": "a"},
        ],
    }
    context = _FakeContext(
        [other], new_page_result={"evaluate_result": evaluate_result}
    )
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, other

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "harvested"
    assert result.opened_on_demand is True
    assert result.turn_count == 1
    assert result.message_count == 2
    minted = context.pages[-1]
    assert minted.closed is True


@pytest.mark.asyncio
async def test_claude_harvest_open_on_demand_login_wall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluate_result = {"login_wall": True, "streaming": False, "turns": []}
    context = _FakeContext([], new_page_result={"evaluate_result": evaluate_result})
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "unauthenticated"
    assert result.opened_on_demand is True
    assert context.pages[-1].closed is True


@pytest.mark.asyncio
async def test_claude_harvest_open_on_demand_incomplete_dom(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    from chat_harvest.archive import archive_dest

    evaluate_result = {"login_wall": False, "streaming": False, "turns": []}
    context = _FakeContext([], new_page_result={"evaluate_result": evaluate_result})
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )

    async def _empty_poll(page, *, max_attempts: int = 20, pause_s: float = 0.25):
        del max_attempts, pause_s
        return await page.evaluate("")

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter._poll_dom",
        _empty_poll,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "unreachable"
    assert result.code == "incomplete_dom"
    assert not archive_dest("claude", CLAUDE_ID).is_file()


@pytest.mark.asyncio
async def test_claude_harvest_open_on_demand_partial_then_full_transcript(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """F8: priming poll may see partial DOM; harvest must use settled full transcript."""
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    partial = {
        "login_wall": False,
        "streaming": False,
        "turns": [{"author": "user", "ordinal": 1, "text": "one"}],
    }
    full = {
        "login_wall": False,
        "streaming": False,
        "turns": [
            {"author": "user", "ordinal": 1, "text": "one"},
            {"author": "assistant", "ordinal": 2, "text": "two"},
        ],
    }
    context = _FakeContext(
        [],
        new_page_result={"evaluate_sequence": [partial, full]},
    )
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, None

    async def _noop_scroll(_page, **_kwargs) -> None:
        return None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.scroll_stabilize",
        _noop_scroll,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "harvested"
    assert result.opened_on_demand is True
    assert result.turn_count == 1
    assert result.message_count == 2
    assert context.pages[-1].closed is True


@pytest.mark.asyncio
async def test_claude_harvest_existing_tab_not_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    evaluate_result = {
        "login_wall": False,
        "streaming": False,
        "turns": [{"author": "user", "ordinal": 1, "text": "hello"}],
    }
    page = _FakeClaudePage(url=CLAUDE_URL, evaluate_result=evaluate_result)
    context = _FakeContext([page])
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, page

    async def _noop_scroll(_page, **_kwargs) -> None:
        return None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.scroll_stabilize",
        _noop_scroll,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
    )
    assert result.outcome == "harvested"
    assert result.opened_on_demand is False
    assert page.closed is False
    assert page.brought_to_front is True


@pytest.mark.asyncio
async def test_claude_probe_opens_on_demand_no_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluate_result = {
        "login_wall": False,
        "streaming": False,
        "turns": [{"author": "assistant", "ordinal": 1, "text": "probe"}],
    }
    context = _FakeContext([], new_page_result={"evaluate_result": evaluate_result})
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_harvest

    result = await execute_claude_harvest(
        url=CLAUDE_URL,
        site="claude",
        conversation_id=CLAUDE_ID,
        cdp_url="http://127.0.0.1:9222",
        metadata_only=True,
    )
    assert result.outcome == "harvested"
    assert result.archive_uri is None
    assert result.opened_on_demand is True


@pytest.mark.asyncio
async def test_claude_paste_grant_refuse() -> None:
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="none",
    )
    assert result.ok is False
    assert result.code == "grant_required"


@pytest.mark.asyncio
async def test_claude_paste_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    page = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_sequence=_paste_growth_sequence("hello", rereads=1, reply="reply"),
    )
    context = _FakeContext([page])
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, page

    async def _fake_harvest_assistant(_page, **_kwargs) -> dict:
        return {"n": 0, "body_len": 0}

    async def _fake_wait(_page, **_kwargs) -> dict:
        return {"n": 1, "body_len": 10}

    async def _fake_find_composer(_page):
        return _FakeComposer()

    async def _noop_scroll(_page, **_kwargs) -> None:
        return None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.harvest_assistant",
        _fake_harvest_assistant,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.wait_assistant_reply",
        _fake_wait,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.find_composer",
        _fake_find_composer,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.scroll_stabilize",
        _noop_scroll,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    async def _noop_submit(_page, _prompt, *, composer=None) -> None:
        return None

    monkeypatch.setattr(
        "claude_bundles.composer_submit.submit_composer_content",
        _noop_submit,
    )

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
        wait_reply=True,
    )
    assert result.ok is True
    assert result.site == "claude"
    assert result.conversation_id == CLAUDE_ID
    assert result.archive_uri
    assert result.send_verified is True


OTHER_CLAUDE_ID = "other-chat-id"
OTHER_CLAUDE_URL = f"https://claude.ai/chat/{OTHER_CLAUDE_ID}"


def _paste_evaluate_with_prompt(prompt: str) -> dict:
    return {
        "login_wall": False,
        "streaming": False,
        "turns": [
            {"author": "user", "ordinal": 1, "text": prompt},
        ],
    }


def _paste_turns(*pairs: tuple[str, str]) -> dict:
    return {
        "login_wall": False,
        "streaming": False,
        "turns": [
            {"author": author, "ordinal": index, "text": text}
            for index, (author, text) in enumerate(pairs, start=1)
        ],
    }


def _paste_growth_sequence(
    prompt: str,
    *,
    rereads: int = 0,
    reply: str | None = None,
) -> list[dict]:
    """Pre-submit snapshot has no user turn; later snapshots end with ``prompt``."""
    pre = _paste_turns(("assistant", "prior"))
    submitted = _paste_turns(("assistant", "prior"), ("user", prompt))
    done = submitted
    if reply is not None:
        done = _paste_turns(
            ("assistant", "prior"),
            ("user", prompt),
            ("assistant", reply),
        )
    return [pre, submitted, *([done] * rereads)]


def _paste_connect_fixture(
    monkeypatch: pytest.MonkeyPatch,
    context: _FakeContext,
) -> None:
    pw = _FakePlaywright()

    async def _fake_connect(_cdp_url: str):
        return pw, object(), context, None

    async def _fake_harvest_assistant(_page, **_kwargs) -> dict:
        return {"n": 0, "body_len": 0}

    async def _fake_find_composer(_page):
        return _FakeComposer()

    async def _noop_scroll(_page, **_kwargs) -> None:
        return None

    async def _noop_submit(_page, _prompt, *, composer=None) -> None:
        return None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.connect_cdp",
        _fake_connect,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.harvest_assistant",
        _fake_harvest_assistant,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.find_composer",
        _fake_find_composer,
    )
    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.scroll_stabilize",
        _noop_scroll,
    )
    monkeypatch.setattr(
        "claude_bundles.composer_submit.submit_composer_content",
        _noop_submit,
    )


@pytest.mark.asyncio
async def test_paste_reuses_open_tab_for_requested_id_when_other_chat_tabs_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _FakeClaudePage(
        url=OTHER_CLAUDE_URL,
        evaluate_result=_paste_evaluate_with_prompt("wrong"),
    )
    target = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_sequence=_paste_growth_sequence("hello"),
    )
    context = _FakeContext([other, target])
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert result.ok is True
    assert result.conversation_id == CLAUDE_ID
    assert target.brought_to_front is True
    assert other.brought_to_front is False
    assert target.keyboard.inserted == ["hello"]
    assert other.keyboard.inserted == []


@pytest.mark.asyncio
async def test_paste_opens_new_tab_when_target_not_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _FakeClaudePage(
        url=OTHER_CLAUDE_URL,
        evaluate_result=_paste_evaluate_with_prompt("stale"),
    )
    context = _FakeContext(
        [other],
        new_page_result={
            "url": CLAUDE_URL,
            "evaluate_sequence": _paste_growth_sequence("hello"),
        },
    )
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    minted = context.pages[-1]
    assert minted.closed is False
    assert result.ok is True
    assert result.conversation_id == CLAUDE_ID
    assert other.brought_to_front is False
    assert other.keyboard.inserted == []
    assert len(context.pages) == 2
    assert minted.url == CLAUDE_URL
    assert minted.keyboard.inserted == ["hello"]


@pytest.mark.asyncio
async def test_paste_returns_target_mismatch_when_live_id_differs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_result=_paste_evaluate_with_prompt("hello"),
    )
    context = _FakeContext([page])
    _paste_connect_fixture(monkeypatch, context)

    async def _submit_navigate(p, _prompt, *, composer=None) -> None:
        p.url = OTHER_CLAUDE_URL

    monkeypatch.setattr(
        "claude_bundles.composer_submit.submit_composer_content",
        _submit_navigate,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert result.ok is False
    assert result.code == "target_mismatch"
    assert result.send_verified is False
    assert CLAUDE_ID in (result.reason or "")
    assert OTHER_CLAUDE_ID in (result.reason or "")


@pytest.mark.asyncio
async def test_paste_default_does_not_wait_for_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    page = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_sequence=(
            _paste_growth_sequence("hello")
            + _paste_growth_sequence("hello", rereads=1, reply="reply")
        ),
    )
    context = _FakeContext([page])
    _paste_connect_fixture(monkeypatch, context)
    wait_calls: list[bool] = []

    async def _track_wait(_page, **_kwargs) -> dict:
        wait_calls.append(True)
        return {"n": 1, "body_len": 10}

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.wait_assistant_reply",
        _track_wait,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert result.ok is True
    assert result.pasted_at
    assert result.archive_uri is None
    assert wait_calls == []

    await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
        wait_reply=True,
    )
    assert wait_calls == [True]


@pytest.mark.asyncio
async def test_paste_unobserved_submit_is_not_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_result={
            "login_wall": False,
            "streaming": False,
            "turns": [{"author": "user", "ordinal": 1, "text": "not the prompt"}],
        },
    )
    context = _FakeContext([page])
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert result.ok is False
    assert result.code == "submit_unverified"
    assert result.send_verified is False


@pytest.mark.asyncio
async def test_paste_wait_reply_false_leaves_minted_page_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext(
        [],
        new_page_result={
            "url": CLAUDE_URL,
            "evaluate_sequence": _paste_growth_sequence("hello"),
        },
    )
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    minted = context.pages[-1]
    assert minted.closed is False
    assert (result.ok, result.send_verified) == (True, True)


@pytest.mark.asyncio
async def test_paste_leaves_minted_page_open_when_submit_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext(
        [],
        new_page_result={
            "url": CLAUDE_URL,
            "evaluate_result": _paste_evaluate_with_prompt("hello"),
        },
    )
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    minted = context.pages[-1]
    assert (result.ok, result.code, minted.closed) == (
        False,
        "submit_unverified",
        False,
    )


@pytest.mark.asyncio
async def test_paste_closes_minted_page_when_composer_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext([], new_page_result={"url": CLAUDE_URL})
    _paste_connect_fixture(monkeypatch, context)

    async def _missing(_page):
        return None

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.find_composer",
        _missing,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert result.code == "unreachable"
    assert context.pages[-1].closed is True


@pytest.mark.asyncio
async def test_paste_closes_minted_page_after_wait_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CORTEX_FILES_ROOT", str(tmp_path))
    context = _FakeContext(
        [],
        new_page_result={
            "url": CLAUDE_URL,
            "evaluate_sequence": _paste_growth_sequence(
                "hello", rereads=1, reply="reply"
            ),
        },
    )
    _paste_connect_fixture(monkeypatch, context)

    async def _fake_wait(_page, **_kwargs) -> dict:
        return {"n": 1, "body_len": 5}

    monkeypatch.setattr(
        "chat_harvest.claude_chat_adapter.wait_assistant_reply",
        _fake_wait,
    )
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
        wait_reply=True,
    )
    assert result.ok is True
    assert context.pages[-1].closed is True


@pytest.mark.asyncio
async def test_paste_unchanged_transcript_matching_prompt_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_result=_paste_evaluate_with_prompt("hello"),
    )
    context = _FakeContext([page])
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert (result.ok, result.code) == (False, "submit_unverified")


@pytest.mark.asyncio
async def test_paste_skips_chat_id_prefix_decoy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy = _FakeClaudePage(
        url=f"https://claude.ai/chat/{CLAUDE_ID}-extra",
        evaluate_result=_paste_evaluate_with_prompt("hello"),
    )
    target = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_sequence=_paste_growth_sequence("hello"),
    )
    context = _FakeContext([decoy, target])
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert decoy.brought_to_front is False
    assert decoy.keyboard.inserted == []
    assert target.brought_to_front is True
    assert target.keyboard.inserted == ["hello"]
    assert result.ok is True
    assert result.conversation_id == CLAUDE_ID


@pytest.mark.asyncio
async def test_paste_skips_query_string_chat_id_decoy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy = _FakeClaudePage(
        url=f"https://claude.ai/chat/unrelated?next=/chat/{CLAUDE_ID}",
        evaluate_result=_paste_evaluate_with_prompt("hello"),
    )
    target = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_sequence=_paste_growth_sequence("hello"),
    )
    context = _FakeContext([decoy, target])
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    assert decoy.brought_to_front is False
    assert decoy.keyboard.inserted == []
    assert target.brought_to_front is True
    assert target.keyboard.inserted == ["hello"]
    assert result.ok is True
    assert result.conversation_id == CLAUDE_ID


@pytest.mark.asyncio
async def test_paste_does_not_reuse_code_session_tab_for_chat_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy = _FakeClaudePage(
        url=f"https://claude.ai/code/session_{CLAUDE_ID}",
        evaluate_result=_paste_evaluate_with_prompt("hello"),
    )
    context = _FakeContext(
        [decoy],
        new_page_result={
            "url": CLAUDE_URL,
            "evaluate_sequence": _paste_growth_sequence("hello"),
        },
    )
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url=CLAUDE_URL,
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    minted = context.pages[-1]
    assert decoy.brought_to_front is False
    assert decoy.keyboard.inserted == []
    assert minted is not decoy
    assert minted.url == CLAUDE_URL
    assert minted.keyboard.inserted == ["hello"]
    assert result.ok is True
    assert result.conversation_id == CLAUDE_ID


@pytest.mark.asyncio
async def test_paste_empty_conversation_id_opens_new_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = _FakeClaudePage(
        url=CLAUDE_URL,
        evaluate_result=_paste_evaluate_with_prompt("hello"),
    )
    context = _FakeContext(
        [existing],
        new_page_result={
            "url": "https://claude.ai/new",
            "evaluate_sequence": _paste_growth_sequence("hello"),
        },
    )
    _paste_connect_fixture(monkeypatch, context)
    from chat_harvest.claude_chat_adapter import execute_claude_paste

    result = await execute_claude_paste(
        url="https://claude.ai/new",
        prompt_text="hello",
        cdp_url="http://127.0.0.1:9222",
        grant="operator",
    )
    minted = context.pages[-1]
    assert existing.brought_to_front is False
    assert existing.keyboard.inserted == []
    assert minted is not existing
    assert minted.keyboard.inserted == ["hello"]
    assert result.ok is True
    assert result.conversation_id == ""
