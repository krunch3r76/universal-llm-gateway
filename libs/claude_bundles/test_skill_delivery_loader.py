"""S-2 loader, R024 identity, and V-5 Customize/MCP parity (library-only)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from claude_bundles.bundle_description import (
    adapt_skill_md_for_claude_ai,
    parse_frontmatter,
)
from claude_bundles.skill_delivery_loader import (
    SkillDeliveryExcludeError,
    adapt_customize_bytes_from_delivery,
    load_skill_delivery_package,
    render_delivery_skill_md,
    skill_md_relative_path,
)

_REPO = Path(__file__).resolve().parents[2]


@pytest.mark.offline
def test_pilot_reasoning_posture_delivery_preserves_frontmatter() -> None:
    pkg = load_skill_delivery_package("reasoning-posture", _REPO)
    rel = skill_md_relative_path("reasoning-posture")
    text = pkg[rel].decode("utf-8")
    fm, body = parse_frontmatter(text)
    assert fm.get("name") == "reasoning-posture"
    assert fm.get("alwaysApply") is True
    assert "reasoning-posture" in (fm.get("trigger_match_terms") or [])
    assert "Steelman before critique" in body


def test_r024_fills_absent_name(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo-pilot"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\n"
        "description: On any demo pilot task read the contract and act once.\n"
        "---\n\n"
        "# Demo pilot\n\nBody.\n",
        encoding="utf-8",
    )
    rendered = render_delivery_skill_md(
        "demo-pilot", skill_md.read_text(), sot_path=skill_md
    )
    fm, _ = parse_frontmatter(rendered)
    assert fm.get("name") == "demo-pilot"
    assert "description:" in rendered.split("---", 2)[1]


def test_r024_conflicting_name_excludes(tmp_path: Path) -> None:
    skill_dir = tmp_path / "demo-pilot"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\n"
        "name: other-name\n"
        "description: On any demo pilot task read the contract and act once.\n"
        "---\n\n"
        "# Demo pilot\n\nBody.\n",
        encoding="utf-8",
    )
    with pytest.raises(SkillDeliveryExcludeError, match="conflicts"):
        render_delivery_skill_md("demo-pilot", skill_md.read_text(), sot_path=skill_md)


def test_r024_empty_name_excludes(tmp_path: Path) -> None:
    skill_md = tmp_path / "demo-pilot" / "SKILL.md"
    skill_md.parent.mkdir()
    skill_md.write_text(
        "---\nname:\ndescription: ok\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    with pytest.raises(SkillDeliveryExcludeError, match="empty name"):
        render_delivery_skill_md("demo-pilot", skill_md.read_text(), sot_path=skill_md)


@pytest.mark.offline
def test_v5_loader_mcp_zip_matches_package_and_customize_adapt() -> None:
    slug = "hypothesize-simulate"
    pkg = load_skill_delivery_package(slug, _REPO)
    rel = skill_md_relative_path(slug)
    mcp_skill_md = pkg[rel]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(rel, mcp_skill_md)
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        assert zf.read(rel) == mcp_skill_md

    rendered = mcp_skill_md.decode("utf-8")
    from_loader = adapt_customize_bytes_from_delivery(rendered, slug=slug)
    adapted, _ = adapt_skill_md_for_claude_ai(rendered, slug=slug)
    assert from_loader == adapted.encode("utf-8")


@pytest.mark.offline
def test_v5_no_silent_inference_loader_roundtrip() -> None:
    slug = "no-silent-inference"
    pkg = load_skill_delivery_package(slug, _REPO)
    rel = skill_md_relative_path(slug)
    assert pkg[rel]
    fm, _ = parse_frontmatter(pkg[rel].decode("utf-8"))
    assert fm.get("name") == slug
