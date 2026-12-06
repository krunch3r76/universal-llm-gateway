"""MCP Skills extension (SEP-2640) — catalog-derived publish set per mount."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_bundles.bundle_description import parse_frontmatter
from claude_bundles.catalog import SkillCatalog, SkillCatalogEntry, load_skill_catalog
from claude_bundles.delivery_loader import load_delivery_package
from claude_bundles.publish_set import privilege_widening, publish_set
from fastmcp import FastMCP
from fastmcp.skills._constants import MAX_SKILL_BYTES, MAX_SKILL_FILES
from fastmcp.skills.provider import SkillCatalogProvider
from fastmcp.skills.skill import Skill
from universal_logging import get_logger

logger = get_logger(__name__)

MCP_LIFE_MOUNT = "/mcp/life"
MCP_CODE_MOUNT = "/mcp/code"
_REPO_DEFAULT = Path(__file__).resolve().parent.parent.parent
_EMPTY_SNAPSHOT_ID = hashlib.sha256(b"").hexdigest()


def _skills_catalog_path(root: Path) -> Path:
    return root / "config" / "skills.yaml"


@dataclass(frozen=True, slots=True)
class SkillsSnapshot:
    """Immutable in-process skills publish snapshot (S-3)."""

    skills: dict[str, Skill]
    exclusions: tuple[str, ...]
    snapshot_id: str


# Back-compat alias for tests and imports.
LifeSkillsSnapshot = SkillsSnapshot


def repo_root() -> Path:
    """Repository root for SOT reads (container ``PROJECT_ROOT`` or checkout).

    ``PROJECT_ROOT`` is the workspaces mount (``/data/project``) for fs tools;
    synced MCP source including ``config/skills.yaml`` lives at the module
    checkout root (``WORKSPACE_ROOT`` / ``_REPO_DEFAULT``). Prefer whichever
    root actually contains the skills catalog.
    """
    checkout = _REPO_DEFAULT.resolve()
    env_raw = os.environ.get("PROJECT_ROOT")
    if env_raw:
        env_root = Path(env_raw).resolve()
        if _skills_catalog_path(env_root).is_file():
            return env_root
        if _skills_catalog_path(checkout).is_file():
            return checkout
        return env_root
    return checkout


def _identity_mismatch(
    slug: str, entry: SkillCatalogEntry, fm: dict[str, Any]
) -> str | None:
    """S-4: slug, SOT directory, and frontmatter ``name`` must agree."""
    dirname = entry.sot_dirname or entry.slug
    name = str(fm.get("name", "")).strip()
    if slug == dirname == name:
        return None
    return (
        f"S-4 identity mismatch slug={slug!r} dirname={dirname!r} "
        f"frontmatter.name={name!r}"
    )


def _privilege_excluded(entry: SkillCatalogEntry, fm: dict[str, Any]) -> str | None:
    """S-6: privilege-widening frontmatter excluded unless catalog row allows."""
    if not privilege_widening(fm):
        return None
    if entry.mcp_skills_privilege_widening_allowed:
        return None
    return "S-6 privilege-widening frontmatter without catalog allow"


def _admit_sot_tree(skill_root: Path) -> str | None:
    """S-8: regular files only, inside root, limits — before reading bytes."""
    if skill_root.is_symlink():
        return "S-8 symlink rejected: skill root"
    if not skill_root.is_dir():
        return f"S-8 skill root is not a directory: {skill_root!s}"
    root = skill_root
    root_real = root.resolve()
    file_count = 0
    total_bytes = 0
    has_skill_md = False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames:
            dir_path = Path(dirpath) / name
            if dir_path.is_symlink():
                rel = dir_path.relative_to(root).as_posix()
                return f"S-8 symlink rejected: {rel}"
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                rel = path.relative_to(root).as_posix()
                return f"S-8 symlink rejected: {rel}"
            if not path.is_file():
                rel = path.relative_to(root).as_posix()
                return f"S-8 non-regular file: {rel}"
            rel = path.relative_to(root).as_posix()
            if not rel or ".." in rel.split("/"):
                return f"S-8 invalid relative path: {rel!r}"
            try:
                path.resolve().relative_to(root_real)
            except ValueError:
                return f"S-8 path escapes skill root: {rel}"
            size = path.stat().st_size
            file_count += 1
            total_bytes += size
            if file_count > MAX_SKILL_FILES:
                return f"S-8 exceeds {MAX_SKILL_FILES} files"
            if total_bytes > MAX_SKILL_BYTES:
                return f"S-8 exceeds {MAX_SKILL_BYTES} bytes"
            if rel == "SKILL.md":
                has_skill_md = True
    if not has_skill_md:
        return "S-8 missing SKILL.md"
    return None


def _snapshot_id(skills: dict[str, Skill]) -> str:
    pairs: list[tuple[str, str]] = []
    for path, skill in sorted(skills.items()):
        for rel, meta in skill.manifest.files.items():
            pairs.append((f"skill://{path}/{rel}", meta.digest))
    payload = "\n".join(f"{u}\t{d}" for u, d in sorted(pairs)).encode()
    return hashlib.sha256(payload).hexdigest()


def build_skills_snapshot(
    repo: Path,
    mount: str,
    *,
    catalog: SkillCatalog | None = None,
) -> SkillsSnapshot:
    """Build a mount publish snapshot; per-slug failures are exclusions only (S-15)."""
    cat = catalog or load_skill_catalog(
        path=repo / "config" / "skills.yaml",
        repo_root=repo,
        validate_sot=False,
    )
    slugs = publish_set(cat, mount)
    skills: dict[str, Skill] = {}
    exclusions: list[str] = []

    for slug in sorted(slugs):
        entry = cat.entries[slug]
        try:
            sot_path, _ = cat.resolve_sot(slug, repo)
        except Exception as exc:
            exclusions.append(f"{slug}: SOT resolve failed: {exc}")
            continue
        tree_reason = _admit_sot_tree(sot_path.parent)
        if tree_reason:
            exclusions.append(f"{slug}: {tree_reason}")
            continue
        try:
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

    return SkillsSnapshot(
        skills=skills,
        exclusions=tuple(exclusions),
        snapshot_id=_snapshot_id(skills) if skills else _EMPTY_SNAPSHOT_ID,
    )


def build_life_skills_snapshot(
    repo: Path,
    *,
    catalog: SkillCatalog | None = None,
) -> LifeSkillsSnapshot:
    """Thin wrapper for the life mount publish snapshot."""
    return build_skills_snapshot(repo, MCP_LIFE_MOUNT, catalog=catalog)


def _attach_provider(mcp: FastMCP, skills: dict[str, Skill]) -> None:
    mcp.add_provider(SkillCatalogProvider(skills))


def register_skills_provider(
    mcp: FastMCP, mount: str, repo: Path | None = None
) -> str:
    """Register ``SkillCatalogProvider`` on a surface server; return ``snapshot_id``."""
    root = (repo or repo_root()).resolve()
    try:
        snapshot = build_skills_snapshot(root, mount)
    except Exception as exc:
        logger.error("mcp.skills.publish.failed %s", exc)
        try:
            _attach_provider(mcp, {})
        except Exception as reg_exc:
            logger.error("mcp.skills.publish.failed %s", reg_exc)
        return _EMPTY_SNAPSHOT_ID
    for line in snapshot.exclusions:
        logger.warning("mcp.skills.publish.exclude %s", line)
    try:
        _attach_provider(mcp, snapshot.skills)
    except Exception as exc:
        logger.error("mcp.skills.publish.failed %s", exc)
        try:
            _attach_provider(mcp, {})
        except Exception as reg_exc:
            logger.error("mcp.skills.publish.failed %s", reg_exc)
        return _EMPTY_SNAPSHOT_ID
    logger.info(
        "mcp.skills.publish mount=%s snapshot_id=%s skills=%d exclusions=%d",
        mount,
        snapshot.snapshot_id,
        len(snapshot.skills),
        len(snapshot.exclusions),
    )
    return snapshot.snapshot_id


def register_life_skills_provider(mcp: FastMCP, repo: Path | None = None) -> str:
    """Register the life-mount skills provider."""
    return register_skills_provider(mcp, MCP_LIFE_MOUNT, repo)
