"""S-2 shared skill delivery-package loader (blueprint §9 S-2).

Returns ``{relative_path: bytes}`` for MCP ``Skill.from_files`` and Customize
adapt. MCP serves these bytes unchanged; Customize-only caps/H1 adapt is
downstream via :func:`~claude_bundles.bundle_description.adapt_skill_md_for_claude_ai`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from claude_bundles.bundle_description import FrontmatterParseError, parse_frontmatter
from claude_bundles.composer_skill_match import normalize_first_h1
from claude_bundles.resolver import _strip_pointer_fences, resolve_sot


class SkillDeliveryExcludeError(ValueError):
    """Skill excluded from delivery — R024 identity or privilege rules."""


def skill_md_relative_path(slug: str) -> str:
    """Zip member path for a single-file skill package (``{slug}/SKILL.md``)."""
    return f"{slug}/SKILL.md"


def _sot_dirname_agrees_with_slug(slug: str, sot_path: Path) -> bool:
    dirname = sot_path.parent.name
    if dirname == slug:
        return True
    try:
        from claude_bundles.catalog import get_skill_catalog

        entry = get_skill_catalog().get(slug)
    except KeyError:
        return False
    expected = entry.sot_dirname or entry.slug
    return dirname == expected


def r024_resolve_name(slug: str, frontmatter: dict[str, Any], *, sot_path: Path) -> str:
    """Apply R024 name disposition; return the canonical ``name`` value.

    Absent ``name`` is filled from *slug* only when the SOT directory segment
    matches the catalog row. Present empty, invalid, or conflicting names exclude.
    """
    if "name" not in frontmatter:
        if not _sot_dirname_agrees_with_slug(slug, sot_path):
            raise SkillDeliveryExcludeError(
                f"{slug}: absent name but SOT dir {sot_path.parent.name!r} "
                f"does not match catalog slug/directory"
            )
        return slug
    raw = frontmatter.get("name")
    name = str(raw).strip() if raw is not None else ""
    if not name:
        raise SkillDeliveryExcludeError(f"{slug}: empty name frontmatter")
    if name != slug:
        raise SkillDeliveryExcludeError(
            f"{slug}: name {name!r} conflicts with catalog slug"
        )
    return name


def _format_frontmatter_block(frontmatter: dict[str, Any]) -> str:
    block = yaml.safe_dump(
        frontmatter,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    ).strip()
    return f"---\n{block}\n---\n\n"


def render_delivery_skill_md(
    slug: str,
    raw: str,
    *,
    sot_path: Path,
) -> str:
    """Render the canonical delivery SKILL.md from SOT (R024 + body inline)."""
    try:
        fm, body = parse_frontmatter(raw)
    except FrontmatterParseError:
        from claude_bundles.resolver import _FRONTMATTER_RE

        match = _FRONTMATTER_RE.match(raw)
        fm: dict[str, Any] = {}
        body = raw[match.end() :].lstrip("\n") if match else raw
    fm = dict(fm)
    resolved_name = r024_resolve_name(slug, fm, sot_path=sot_path)
    fm["name"] = resolved_name
    cleaned = _strip_pointer_fences(body)
    cleaned, _ = normalize_first_h1(slug, cleaned)
    header = _format_frontmatter_block(fm)
    return header + cleaned if cleaned else header


def load_skill_delivery_package(
    slug: str,
    repo_root: Path | None = None,
) -> dict[str, bytes]:
    """Load one skill delivery package: ``{relative_path: bytes}``."""
    root = (repo_root or Path(__file__).resolve().parents[2]).resolve()
    path, _label = resolve_sot(slug, root)
    raw = path.read_text(encoding="utf-8", errors="replace")
    if not raw.strip():
        raise SkillDeliveryExcludeError(f"{slug}: empty SOT at {path}")
    rendered = render_delivery_skill_md(slug, raw, sot_path=path)
    rel = skill_md_relative_path(slug)
    return {rel: rendered.encode("utf-8")}


def adapt_customize_bytes_from_delivery(rendered: str, *, slug: str) -> bytes:
    """Customize upload bytes from canonical delivery SKILL.md text."""
    from claude_bundles.bundle_description import adapt_skill_md_for_claude_ai

    adapted, _ = adapt_skill_md_for_claude_ai(rendered, slug=slug)
    return adapted.encode("utf-8")
