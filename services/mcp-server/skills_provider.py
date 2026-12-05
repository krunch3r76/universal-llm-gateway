"""Life-mount MCP Skills extension (SEP-2640) — catalog-derived publish set only."""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_bundles.bundle_description import parse_frontmatter
from claude_bundles.catalog import SkillCatalog, SkillCatalogEntry, load_skill_catalog
from claude_bundles.delivery_loader import load_delivery_package
from claude_bundles.publish_set import privilege_widening, publish_set
from fastmcp import FastMCP
from fastmcp.skills.provider import SkillCatalogProvider
from fastmcp.skills.skill import Skill

logger = logging.getLogger(__name__)

_LIFE_MOUNT = "/mcp/life"
_REPO_DEFAULT = Path(__file__).resolve().parent.parent.parent


@dataclass(frozen=True, slots=True)
class LifeSkillsSnapshot:
    """Immutable in-process skills publish snapshot (S-3)."""

    skills: dict[str, Skill]
    exclusions: tuple[str, ...]
    snapshot_id: str


def repo_root() -> Path:
    """Repository root for SOT reads (container ``PROJECT_ROOT`` or checkout)."""
    return Path(os.environ.get("PROJECT_ROOT", _REPO_DEFAULT)).resolve()


def _identity_mismatch(
    slug: str, entry: SkillCatalogEntry, fm: dict[str, Any]
) -> str | None:
    """S-4: slug, SOT directory, and frontmatter ``name`` must agree."""
    dirname = entry.sot_dirname or entry.slug
    name = str(fm.get("name", "")).strip()
    if slug == dirname == name:
        return None
    return f"S-4 identity mismatch slug={slug!r} dirname={dirname!r} frontmatter.name={name!r}"


def _privilege_excluded(entry: SkillCatalogEntry, fm: dict[str, Any]) -> str | None:
    """S-6: privilege-widening frontmatter excluded unless catalog row allows."""
    if not privilege_widening(fm):
        return None
    if entry.mcp_skills_privilege_widening_allowed:
        return None
    return "S-6 privilege-widening frontmatter without catalog allow"


def _snapshot_id(skills: dict[str, Skill]) -> str:
    pairs: list[tuple[str, str]] = []
    for path, skill in sorted(skills.items()):
        for rel, meta in skill.manifest.files.items():
            uri = f"skill://{path}/{rel}"
            pairs.append((uri, meta.digest))
    payload = "\n".join(f"{u}\t{d}" for u, d in sorted(pairs)).encode()
    return hashlib.sha256(payload).hexdigest()


def build_life_skills_snapshot(
    repo: Path,
    *,
    catalog: SkillCatalog | None = None,
) -> LifeSkillsSnapshot:
    """Build the life publish snapshot; per-slug failures are exclusions only (S-15)."""
    cat = catalog or load_skill_catalog(repo_root=repo, validate_sot=False)
    slugs = publish_set(cat, _LIFE_MOUNT)
    skills: dict[str, Skill] = {}
    exclusions: list[str] = []

    for slug in sorted(slugs):
        entry = cat.entries[slug]
        try:
            sot_path, _ = cat.resolve_sot(slug, repo)
            fm, _ = parse_frontmatter(sot_path.read_text(encoding="utf-8"))
        except Exception as exc:
            exclusions.append(f"{slug}: SOT frontmatter read failed: {exc}")
            continue
        admission = _identity_mismatch(slug, entry, fm) or _privilege_excluded(
            entry, fm
        )
        if admission:
            exclusions.append(f"{slug}: {admission}")
            continue
        try:
            files = load_delivery_package(repo, slug)
        except Exception as exc:
            exclusions.append(f"{slug}: loader failed: {exc}")
            continue
        if "SKILL.md" not in files:
            exclusions.append(f"{slug}: delivery package missing SKILL.md")
            continue
        try:
            skill = Skill.from_files({path: content for path, content in files.items()})
        except ValueError as exc:
            exclusions.append(f"{slug}: S-8 admission failed: {exc}")
            continue
        if skill.name != slug:
            exclusions.append(f"{slug}: S-4 skill.name {skill.name!r} != catalog slug")
            continue
        skills[slug] = skill

    snap = _snapshot_id(skills)
    return LifeSkillsSnapshot(
        skills=skills, exclusions=tuple(exclusions), snapshot_id=snap
    )


def register_life_skills_provider(mcp: FastMCP, repo: Path | None = None) -> str:
    """Register ``SkillCatalogProvider`` on the life server; return ``snapshot_id``."""
    root = (repo or repo_root()).resolve()
    snapshot = build_life_skills_snapshot(root)
    for line in snapshot.exclusions:
        logger.warning("mcp.skills.publish.exclude %s", line)
    provider = SkillCatalogProvider(snapshot.skills)
    mcp.add_provider(provider)
    logger.info(
        "mcp.skills.publish mount=%s snapshot_id=%s skills=%d exclusions=%d",
        _LIFE_MOUNT,
        snapshot.snapshot_id,
        len(snapshot.skills),
        len(snapshot.exclusions),
    )
    return snapshot.snapshot_id
