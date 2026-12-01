"""Hop/resume skill section load plans."""

from __future__ import annotations

import pytest

from bus_watch.hop_skill_sections import (
    LoadedKey,
    build_skill_section_plan,
    format_skill_load_block,
    measure_operation_skill_utf8,
)

pytestmark = pytest.mark.offline


def test_checkpoint_hop_plan_loads_section_bodies() -> None:
    bodies, overhead = measure_operation_skill_utf8("checkpoint_hop")
    assert bodies > 0
    assert overhead > 0


def test_mailbox_hop_plan_loads_hop_skill_section() -> None:
    from bus_watch import hop_skill_sections as hss

    block = format_skill_load_block("mailbox_hop")
    assert "mailbox_hop" in block
    assert "Hop skill (a:45526)" not in block
    assert "liaison-ide-hop.py" not in block
    plan = build_skill_section_plan("mailbox_hop")
    hop_rows = [
        row
        for row in plan
        if row.slug == "ide-continuity"
        and row.status == "ok"
        and row.section == "Startup section load (house paths)"
    ]
    assert len(hop_rows) >= 1
    assert hop_rows[0].body_utf8_bytes > 0
    skill_path = hss._skill_path("ide-continuity", "ide-continuity")
    assert skill_path is not None
    assert "cursor-plugins/ulg-ecosystem/skills" in str(skill_path)
    bodies, overhead = measure_operation_skill_utf8("mailbox_hop")
    assert bodies > 0
    assert overhead > 0


def test_stale_skip_only_when_hash_matches() -> None:
    plan = build_skill_section_plan("house_resume")
    first = next(row for row in plan if row.status == "ok")
    loaded = {_load_key(first)}
    again = build_skill_section_plan("house_resume", already_loaded=loaded)
    assert any(row.status == "stale_skip" for row in again)


def _load_key(row) -> LoadedKey:
    assert row.read_sha256
    return (row.slug, row.section, row.read_sha256)


def test_house_resume_block_lists_md_read() -> None:
    block = format_skill_load_block("house_resume")
    assert "md_read" in block
    assert "house_resume" in block


def test_compact_block_names_sections() -> None:
    plan = build_skill_section_plan("house_resume")
    block = format_skill_load_block("house_resume", detail="compact")
    assert "checkpoint-discipline" in block
    assert "..." not in block
    for row in plan:
        if row.status == "ok":
            assert row.section in block
            assert row.path in block
        if row.status == "missing_section":
            assert "BLOCKED" in block


def test_core_sections_do_not_double_count_h1() -> None:
    bodies, _overhead = measure_operation_skill_utf8("house_resume")
    assert bodies < 25_000
