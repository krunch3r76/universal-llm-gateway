"""Overflow grok_boot_packet assemble|validate (AC10)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.grok_boot_packet import grok_boot_packet_dispatch

pytestmark = pytest.mark.offline

_TEMPLATES = Path("/mnt/torus/mcp-data/files/notes/system/runbooks/grok-bot-boot-templates.md")


def _template_fence() -> str:
    text = _TEMPLATES.read_text(encoding="utf-8")
    start = text.index("```\n") + 4
    end = text.index("\n```", start)
    return text[start:end]


def _work_fields() -> dict[str, str]:
    return {"work_key": "todo:t", "ask": "a", "acceptance": "c"}


def test_overflow_missing_template_text() -> None:
    out = grok_boot_packet_dispatch("assemble", {"first_seat": True, "work_fields": _work_fields()})
    assert out["ok"] is False
    assert out["code"] == "missing_template_text"


def test_overflow_cite_requires_uri() -> None:
    out = grok_boot_packet_dispatch(
        "assemble",
        {
            "template_text": _template_fence(),
            "first_seat": False,
            "work_fields": _work_fields(),
        },
    )
    assert out["ok"] is False
    assert out["code"] == "cite_requires_uri"


def test_overflow_assemble_then_validate_first_seat() -> None:
    assembled = grok_boot_packet_dispatch(
        "assemble",
        {
            "template_text": _template_fence(),
            "first_seat": True,
            "work_fields": _work_fields(),
        },
    )
    assert assembled["ok"] is True
    validated = grok_boot_packet_dispatch(
        "validate", {"body": assembled["body"]}
    )
    assert validated["ok"] is True


def test_overflow_assemble_validate_mismatch() -> None:
    bad_tpl = (
        "4a. FIRST LOOK:\n"
        "4b. MAILBOX: FRESH: 1\n"
        "4c. COMPUTER CHECK: enough body text here for validation\n"
        "5. WORK: work_key=k; ask=a; acceptance=c\n"
    )
    out = grok_boot_packet_dispatch(
        "assemble",
        {
            "template_text": bad_tpl,
            "first_seat": True,
            "work_fields": _work_fields(),
        },
    )
    assert out["ok"] is False
    assert out["code"] == "assemble_validate_mismatch"


def test_overflow_validate_startup_packet_invalid() -> None:
    out = grok_boot_packet_dispatch("validate", {"body": "not a packet"})
    assert out["ok"] is False
    assert out["code"] in {"startup_packet_invalid", "first_look_incomplete"}
