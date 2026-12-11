"""Tests for grok_boot_packet — First Look, readiness, assemble, validate (AC1–AC6a, AC11, AC15)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from cursor_bridge.grok_boot_packet import (
    PIN_CORE_SHA,
    PIN_TEMPLATES_SHA,
    RECEIPT_BOOT_SHA,
    SKILLS_DIGEST_FIXTURE,
    URI_BOOT,
    URI_CORE,
    URI_DESIGN,
    URI_READINESS_PREFIX,
    assemble_startup_packet,
    parse_first_look_receipt,
    parse_receipt,
    parse_skill_bodies_from_rebuild_markdown,
    probe_startup_packet_route,
    render_first_look_receipt,
    skills_digest,
    stale_receipt,
    startup_packet_pin_catalog,
    validate_startup_packet,
)

pytestmark = pytest.mark.offline

_TEMPLATES = Path("/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-templates.md")
_SKILLS = Path("/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-skills.md")
_READINESS = Path(
    "/mnt/torus/mcp-data/files/notes/tmp/grok-bot/readiness/"
    "a6f2e4ec-eed6-49f3-9d47-0214636b40fa.md"
)
_CORE = Path("/mnt/torus/mcp-data/files/notes/system/grand-impresario/core.md")


def _startup_fence_template() -> str:
    text = _TEMPLATES.read_text(encoding="utf-8")
    start = text.index("```\n") + 4
    end = text.index("\n```", start)
    return text[start:end]


def _work_fields() -> dict[str, str]:
    return {
        "work_key": "todo:example",
        "ask": "Verify packet plumbing.",
        "acceptance": "pytest green",
        "arch_context": "libs/cursor_bridge",
    }


def _valid_first_seat_packet() -> str:
    return assemble_startup_packet(
        template_text=_startup_fence_template(),
        first_seat=True,
        work_fields=_work_fields(),
    )


@pytest.fixture(scope="module")
def valid_packet() -> str:
    return _valid_first_seat_packet()


def test_ac1_assembler_first_look_markers(valid_packet: str) -> None:
    assert URI_CORE in valid_packet
    assert URI_DESIGN in valid_packet
    assert URI_BOOT in valid_packet
    assert "§ 4" in valid_packet and "workflow" in valid_packet.lower()
    assert "Records and reports" in valid_packet
    assert "Hops" in valid_packet
    assert "Do this" in valid_packet
    assert "item 10" in valid_packet
    assert "5.7" in valid_packet or "Hop@contextUsagePercent" in valid_packet


def test_ac2_first_seat_includes_computer_check(valid_packet: str) -> None:
    assert "COMPUTER CHECK" in valid_packet
    verdict = validate_startup_packet(valid_packet)
    assert verdict["ok"] is True


def test_ac2_cite_requires_uri_and_stale_clause() -> None:
    tpl = _startup_fence_template()
    uri = f"{URI_READINESS_PREFIX}machine.md"
    body = assemble_startup_packet(
        template_text=tpl,
        first_seat=False,
        readiness_receipt_uri=uri,
        readiness_receipt_sha="abc" * 16,
        work_fields=_work_fields(),
    )
    assert uri in body
    assert "boot §1.1" in body
    assert "receipt boot sha" in body.lower() or "stale" in body.lower()


def test_ac3_parse_receipt_and_stale_table() -> None:
    raw = _READINESS.read_text(encoding="utf-8")
    assert hashlib.sha256(raw.encode()).hexdigest().startswith("1f0aa0d7")
    parsed = parse_receipt(raw)
    assert parsed["outcome"] == "pass"
    assert parsed["boot_sha256"] == RECEIPT_BOOT_SHA
    assert parsed["skills_digest"] == SKILLS_DIGEST_FIXTURE
    stale, reasons = stale_receipt(
        parsed, boot_sha256="dead" * 16, skills_digest_hex=SKILLS_DIGEST_FIXTURE
    )
    assert stale is True
    assert "boot_sha_mismatch" in reasons
    fresh, reasons2 = stale_receipt(
        parsed, boot_sha256=RECEIPT_BOOT_SHA, skills_digest_hex=SKILLS_DIGEST_FIXTURE
    )
    assert fresh is False
    assert reasons2 == []


def test_ac3_skills_digest_fixture() -> None:
    bodies = parse_skill_bodies_from_rebuild_markdown(_SKILLS.read_text(encoding="utf-8"))
    assert len(bodies) >= 4
    assert skills_digest(bodies) == SKILLS_DIGEST_FIXTURE


def test_ac4_route_probe(valid_packet: str) -> None:
    assert probe_startup_packet_route(valid_packet) is True


def test_ac5_pin_catalog_and_templates_pin() -> None:
    catalog = startup_packet_pin_catalog()
    assert catalog["templates"] == PIN_TEMPLATES_SHA
    assert catalog["core"] == PIN_CORE_SHA
    if _CORE.is_file():
        live = hashlib.sha256(_CORE.read_bytes()).hexdigest()
        assert catalog["core"] == live


def test_ac6a_first_look_receipt_round_trip() -> None:
    rendered = render_first_look_receipt(
        agent_id="agent-1",
        pins=[
            {"uri": URI_CORE, "read_sha256": PIN_CORE_SHA},
        ],
        readiness="pass",
        utc_timestamp="2026-12-10T18:00:00Z",
    )
    parsed = parse_first_look_receipt(rendered)
    assert parsed.agent_id == "agent-1"
    assert parsed.utc_timestamp == "2026-12-10T18:00:00Z"
    assert parsed.pins[0]["uri"] == URI_CORE


def test_ac11_no_os_environ_reads_in_module() -> None:
    source = (Path(__file__).resolve().parent.parent / "grok_boot_packet.py").read_text()
    assert "os.environ" not in source
    assert "getenv" not in source


def test_ac15_near_miss_empty_4a_pins() -> None:
    bad = _valid_first_seat_packet().replace(URI_CORE, "").replace(URI_DESIGN, "")
    out = validate_startup_packet(bad)
    assert out["ok"] is False
    assert out["code"] == "first_look_incomplete"


def test_m1_first_look_markers_only_in_work_fail(valid_packet: str) -> None:
    lines: list[str] = []
    in_4a = False
    marker_blob = (
        f"{URI_CORE} §4 workflow §9 Records and reports §10 Hops; "
        f"{URI_DESIGN} Do this item 10 Land each increment; "
        f"{URI_BOOT} §5.7 Lean window"
    )
    for line in valid_packet.splitlines():
        if re.match(r"^4a\.\s", line, re.IGNORECASE):
            in_4a = True
            lines.append("4a. FIRST LOOK:")
            continue
        if re.match(r"^4b\.\s", line, re.IGNORECASE):
            in_4a = False
        if in_4a:
            continue
        if re.match(r"^5\.\s*WORK:", line):
            line = f"{line} {marker_blob}"
        lines.append(line)
    body = "\n".join(lines) + "\n"
    out = validate_startup_packet(body)
    assert out["ok"] is False
    assert out["code"] == "first_look_incomplete"


def test_m2_readiness_uri_in_4b_prose_fails(valid_packet: str) -> None:
    body = re.sub(
        r"^4c\..*\n",
        "",
        valid_packet,
        count=1,
        flags=re.MULTILINE,
    )
    body = body.replace(
        "4b. MAILBOX",
        f"4b. MAILBOX (note: COMPUTER CHECK see {URI_READINESS_PREFIX}later)",
        1,
    )
    out = validate_startup_packet(body)
    assert out["ok"] is False
    assert out["code"] == "readiness_block_missing"


def test_m2_empty_4c_followed_by_extra_heading_fails(valid_packet: str) -> None:
    body = valid_packet.replace(
        "4c. COMPUTER CHECK",
        "4c. COMPUTER CHECK:\n4d. EXTRA: filler line",
        1,
    )
    out = validate_startup_packet(body)
    assert out["ok"] is False
    assert out["code"] == "readiness_block_missing"


def test_l2_pointer_line_not_first_is_commission_pointer() -> None:
    from cursor_bridge.grok_boot_packet import is_commission_pointer_text
    from interlocutor.text_body import pointer_body_for_large_text

    pointer = pointer_body_for_large_text(
        source_uri="cortex://notes/tmp/x.md", body_bytes=9000
    )
    text = f"BOOT: preamble line\n{pointer}"
    assert is_commission_pointer_text(text) is True


def test_ac15_empty_computer_check_without_cite() -> None:
    body = _valid_first_seat_packet()
    trimmed = re.sub(
        r"^4c\..*$",
        "4c. COMPUTER CHECK",
        body,
        count=1,
        flags=re.MULTILINE,
    )
    out = validate_startup_packet(trimmed)
    assert out["ok"] is False
    assert out["code"] == "readiness_block_missing"
