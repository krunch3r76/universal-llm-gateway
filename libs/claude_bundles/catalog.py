"""Typed loader for ``config/skills.yaml`` — sole skill-placement authority."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal

import yaml

SurfaceClass = Literal["cursor_only", "shared_sync", "life_local"]
McpSurface = Literal["none", "life", "code"]
McpSkillsDeliveryMount = Literal["life", "code"]
# ``False`` = off; ``True`` = every mount admitted by ``mcp_surface_required``;
# ``frozenset[str]`` = explicit mount subset (intersected with tier admission).
McpSkillsDelivery = bool | frozenset[str]

_SURFACE_CLASSES: Final[frozenset[str]] = frozenset(
    {"cursor_only", "shared_sync", "life_local"}
)
_MCP_SURFACES: Final[frozenset[str]] = frozenset({"none", "life", "code"})
_MCP_DELIVERY_MOUNTS: Final[frozenset[str]] = frozenset({"life", "code"})
_CLAUDE_AI_CLASSES: Final[frozenset[str]] = frozenset({"shared_sync", "life_local"})

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CATALOG = _REPO_ROOT / "config" / "skills.yaml"
_WS = "workspaces://universal-llm-gateway"


@dataclass(frozen=True, slots=True)
class HostLocalSotAbsence:
    """Expected host-local SOT body missing on disk — reported, not load-aborting."""

    slug: str
    path: Path


@dataclass(frozen=True, slots=True)
class SkillCatalogEntry:
    """One authoritative placement row."""

    slug: str
    surface_class: SurfaceClass
    mcp_surface_required: McpSurface
    aliases: tuple[str, ...] = ()
    delivery_priority: int | None = None
    sot_dirname: str | None = None
    host_local: bool = False
    mcp_skills_delivery: McpSkillsDelivery = False
    mcp_skills_privilege_widening_allowed: bool = False


@dataclass(frozen=True, slots=True)
class SkillCatalog:
    """Validated skill-placement catalog with derived query views."""

    entries: dict[str, SkillCatalogEntry]
    alias_to_canonical: dict[str, str]
    host_local_absences: tuple[HostLocalSotAbsence, ...] = ()

    def get(self, slug: str) -> SkillCatalogEntry:
        key = self.canonical_slug(slug)
        try:
            return self.entries[key]
        except KeyError as exc:
            raise KeyError(f"slug {slug!r} absent from skill catalog") from exc

    def canonical_slug(self, slug_or_id: str) -> str:
        raw = slug_or_id.strip()
        if raw.startswith("agent_skill:"):
            raw = raw.removeprefix("agent_skill:")
        elif raw.startswith("rule:"):
            raw = raw.removeprefix("rule:")
        elif ":" in raw and not raw.startswith("workspaces://"):
            raw = raw.split(":", 1)[1]
        return self.alias_to_canonical.get(raw, raw)

    def surface_class_for(self, slug: str) -> SurfaceClass:
        return self.get(slug).surface_class

    def mcp_surface_required_for(self, slug: str) -> McpSurface:
        return self.get(slug).mcp_surface_required

    def requires_mcp(self, slug: str) -> bool:
        return self.mcp_surface_required_for(slug) != "none"

    def slugs(self, *, surface_class: SurfaceClass | None = None) -> list[str]:
        if surface_class is None:
            return sorted(self.entries)
        return sorted(
            slug
            for slug, entry in self.entries.items()
            if entry.surface_class == surface_class
        )

    def shared_sync_slugs(self) -> list[str]:
        return self.slugs(surface_class="shared_sync")

    def life_local_slugs(self) -> list[str]:
        return self.slugs(surface_class="life_local")

    def cursor_only_slugs(self) -> list[str]:
        return self.slugs(surface_class="cursor_only")

    def cursor_indexed_slugs(self) -> list[str]:
        return sorted(
            slug
            for slug, entry in self.entries.items()
            if entry.surface_class in ("shared_sync", "cursor_only")
        )

    def claude_ai_targets(self) -> list[str]:
        """Desired Customize → Skills set (shared_sync ∪ life_local)."""
        return sorted(
            slug
            for slug, entry in self.entries.items()
            if entry.surface_class in _CLAUDE_AI_CLASSES
        )

    def source_uri_for(self, slug: str, repo_root: Path | None = None) -> str:
        entry = self.get(slug)
        dirname = entry.sot_dirname or entry.slug
        root = repo_root or _REPO_ROOT
        plugin = (
            root / "cursor-plugins" / "ulg-ecosystem" / "skills" / dirname / "SKILL.md"
        )
        if plugin.is_file():
            return f"{_WS}/cursor-plugins/ulg-ecosystem/skills/{dirname}/SKILL.md"
        if entry.surface_class == "life_local":
            return f"{_WS}/.claude/skills/{dirname}/SKILL.md"
        return f"{_WS}/.cursor/skills/{dirname}/SKILL.md"

    def resolve_sot(self, slug: str, repo_root: Path) -> tuple[Path, str]:
        entry = self.get(slug)
        dirname = entry.sot_dirname or entry.slug
        plugin = (
            repo_root
            / "cursor-plugins"
            / "ulg-ecosystem"
            / "skills"
            / dirname
            / "SKILL.md"
        )
        if plugin.is_file():
            return plugin, "cursor-plugins/ulg-ecosystem/skills"
        if entry.surface_class == "life_local":
            path = repo_root / ".claude" / "skills" / dirname / "SKILL.md"
            label = ".claude/skills"
        else:
            path = repo_root / ".cursor" / "skills" / dirname / "SKILL.md"
            label = ".cursor/skills"
        if path.is_file():
            return path, label
        raise FileNotFoundError(f"no SOT for {entry.slug!r} — searched: {path}")

    def delivery_priority_for(self, slug: str) -> int | None:
        return self.get(slug).delivery_priority


class CatalogValidationError(ValueError):
    """Fail-loud catalog invariant violation."""


def _parse_mcp_skills_delivery(slug: str, raw: object) -> McpSkillsDelivery:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, list):
        mounts: list[str] = []
        for item in raw:
            mount = str(item).strip()
            if mount not in _MCP_DELIVERY_MOUNTS:
                raise CatalogValidationError(
                    f"{slug}: illegal mcp_skills_delivery mount {mount!r}; "
                    f"expected one of {sorted(_MCP_DELIVERY_MOUNTS)}"
                )
            mounts.append(mount)
        if not mounts:
            raise CatalogValidationError(
                f"{slug}: mcp_skills_delivery list must not be empty"
            )
        return frozenset(mounts)
    raise CatalogValidationError(
        f"{slug}: mcp_skills_delivery must be a boolean or list of mounts "
        f"(life, code)"
    )


def _parse_entry(slug: str, raw: object) -> SkillCatalogEntry:
    if not isinstance(raw, dict):
        raise CatalogValidationError(f"{slug}: row must be a mapping")
    surface = raw.get("surface_class")
    mcp = raw.get("mcp_surface_required")
    if surface not in _SURFACE_CLASSES:
        raise CatalogValidationError(
            f"{slug}: illegal surface_class {surface!r}; "
            f"expected one of {sorted(_SURFACE_CLASSES)}"
        )
    if mcp not in _MCP_SURFACES:
        raise CatalogValidationError(
            f"{slug}: illegal mcp_surface_required {mcp!r}; "
            f"expected one of {sorted(_MCP_SURFACES)}"
        )
    if surface in _CLAUDE_AI_CLASSES and mcp == "code":
        raise CatalogValidationError(
            f"{slug}: Claude.ai target (surface_class={surface}) "
            "cannot require mcp_surface_required=code"
        )
    aliases_raw = raw.get("aliases") or []
    if not isinstance(aliases_raw, list):
        raise CatalogValidationError(f"{slug}: aliases must be a list")
    aliases = tuple(str(a).strip() for a in aliases_raw if str(a).strip())
    priority = raw.get("delivery_priority")
    if priority is not None and not isinstance(priority, int):
        raise CatalogValidationError(f"{slug}: delivery_priority must be int")
    sot_dirname = raw.get("sot_dirname")
    if sot_dirname is not None and (
        not isinstance(sot_dirname, str) or not sot_dirname.strip()
    ):
        raise CatalogValidationError(f"{slug}: sot_dirname must be a non-empty string")
    host_local = raw.get("host_local", False)
    if not isinstance(host_local, bool):
        raise CatalogValidationError(f"{slug}: host_local must be a boolean")
    if host_local and surface != "cursor_only":
        raise CatalogValidationError(
            f"{slug}: host_local is only valid for surface_class=cursor_only"
        )
    mcp_skills_delivery = _parse_mcp_skills_delivery(
        slug, raw.get("mcp_skills_delivery", False)
    )
    privilege_allowed = raw.get("mcp_skills_privilege_widening_allowed", False)
    if not isinstance(privilege_allowed, bool):
        raise CatalogValidationError(
            f"{slug}: mcp_skills_privilege_widening_allowed must be a boolean"
        )
    return SkillCatalogEntry(
        slug=slug,
        surface_class=surface,  # type: ignore[arg-type]
        mcp_surface_required=mcp,  # type: ignore[arg-type]
        aliases=aliases,
        delivery_priority=priority,
        sot_dirname=str(sot_dirname).strip() if sot_dirname else None,
        host_local=host_local,
        mcp_skills_delivery=mcp_skills_delivery,
        mcp_skills_privilege_widening_allowed=privilege_allowed,
    )


def _plugin_census_slugs(repo_root: Path) -> set[str]:
    """Slugs shipped via ulg-ecosystem plugin (Cursor discovery SoT)."""
    census = repo_root / "cursor-plugins" / "ulg-ecosystem" / "SKILLS_CENSUS.txt"
    if not census.is_file():
        return set()
    out: set[str] = set()
    for line in census.read_text(encoding="utf-8").splitlines():
        slug = line.split("#", 1)[0].strip()
        if not slug:
            continue
        skill = (
            repo_root
            / "cursor-plugins"
            / "ulg-ecosystem"
            / "skills"
            / slug
            / "SKILL.md"
        )
        if skill.is_file():
            out.add(slug)
    return out


def _is_retired_sot(path: Path) -> bool:
    """True when a SOT body carries ``lifecycle: retired`` in its frontmatter.

    A retired body stays on disk as a tombstone but must drop out of the catalog,
    otherwise its row keeps the slug in ``cursor_indexed_slugs()`` and the entity
    reconcile check demands a live ``agent_skill`` the retirement removed.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if not text.startswith("---"):
        return False
    _, _, rest = text.partition("\n")
    block, sep, _ = rest.partition("\n---")
    if not sep:
        return False
    try:
        front = yaml.safe_load(block) or {}
    except yaml.YAMLError:
        return False
    return isinstance(front, dict) and str(front.get("lifecycle", "")) == "retired"


def _active_sot_slugs(repo_root: Path) -> set[str]:
    cursor = {
        path.parent.name
        for path in (repo_root / ".cursor" / "skills").glob("*/SKILL.md")
        if path.parent.name != "README" and not _is_retired_sot(path)
    }
    # Plugin census is Cursor-indexed via the installed plugin, not .cursor/skills.
    return cursor | _plugin_census_slugs(repo_root)


def check_sot_catalog_parity(
    repo_root: Path | None = None,
    *,
    catalog_path: Path | None = None,
) -> None:
    """Validate bidirectional parity between active Cursor SOTs and catalog rows.

    Active SOTs are plugin census slugs plus ``.cursor/skills`` bodies. Catalog
    rows for ``shared_sync`` and ``cursor_only`` must match exactly. Also
    validates life_local rows and resolvable plugin/hub SOT paths.

    Args:
        repo_root: Repository root (defaults to package repo root).
        catalog_path: Optional override for ``config/skills.yaml``.

    Returns:
        None when parity holds.

    Raises:
        CatalogValidationError: When census, catalog, or life_local SOT parity fails.
    """
    root = repo_root or _REPO_ROOT
    load_skill_catalog(path=catalog_path, repo_root=root, validate_sot=True)


def _host_local_cursor_dirnames(catalog: SkillCatalog) -> frozenset[str]:
    return frozenset(
        (entry.sot_dirname or entry.slug)
        for entry in catalog.entries.values()
        if entry.surface_class == "cursor_only" and entry.host_local
    )


def _cursor_parity_catalog_dirs(catalog: SkillCatalog) -> set[str]:
    return {
        (entry.sot_dirname or entry.slug)
        for entry in catalog.entries.values()
        if entry.surface_class in ("shared_sync", "cursor_only")
        and not entry.host_local
    }


def _collect_host_local_absences(
    catalog: SkillCatalog, repo_root: Path
) -> tuple[HostLocalSotAbsence, ...]:
    absences: list[HostLocalSotAbsence] = []
    for slug in catalog.life_local_slugs():
        entry = catalog.entries[slug]
        dirname = entry.sot_dirname or slug
        path = repo_root / ".claude" / "skills" / dirname / "SKILL.md"
        if not path.is_file():
            absences.append(HostLocalSotAbsence(slug=slug, path=path))
    for slug, entry in catalog.entries.items():
        if not entry.host_local:
            continue
        dirname = entry.sot_dirname or slug
        path = repo_root / ".cursor" / "skills" / dirname / "SKILL.md"
        if not path.is_file():
            absences.append(HostLocalSotAbsence(slug=slug, path=path))
    return tuple(absences)


def _validate_sot_coverage(catalog: SkillCatalog, repo_root: Path) -> None:
    """Cursor parity + resolvable hub SOTs; host-local misses are reported separately."""
    errors: list[str] = []
    host_local_dirs = _host_local_cursor_dirnames(catalog)
    cursor_sots = _active_sot_slugs(repo_root) - host_local_dirs
    catalog_dirs = _cursor_parity_catalog_dirs(catalog)
    missing_rows = sorted(cursor_sots - catalog_dirs)
    if missing_rows:
        errors.append(f"active Cursor SOTs missing catalog rows: {missing_rows}")
    extra_rows = sorted(catalog_dirs - cursor_sots)
    if extra_rows:
        errors.append(f"catalog cursor rows without Cursor SOT: {extra_rows}")

    for slug in catalog.life_local_slugs():
        entry = catalog.entries[slug]
        dirname = entry.sot_dirname or slug
        cursor_path = repo_root / ".cursor" / "skills" / dirname / "SKILL.md"
        if cursor_path.is_file():
            errors.append(
                f"life_local {slug!r} must not also have Cursor SOT {cursor_path}"
            )

    for slug, entry in catalog.entries.items():
        if entry.surface_class == "life_local":
            continue
        if entry.host_local:
            continue
        try:
            catalog.resolve_sot(slug, repo_root)
        except FileNotFoundError as exc:
            errors.append(str(exc))

    if errors:
        raise CatalogValidationError("; ".join(errors))


def load_skill_catalog(
    path: Path | None = None,
    *,
    repo_root: Path | None = None,
    validate_sot: bool = True,
) -> SkillCatalog:
    """Load and validate the skill catalog (fail-loud)."""
    catalog_path = path or _DEFAULT_CATALOG
    root = repo_root or _REPO_ROOT
    if not catalog_path.is_file():
        raise CatalogValidationError(f"skill catalog missing: {catalog_path}")
    raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    skills_raw = raw.get("skills")
    if not isinstance(skills_raw, dict) or not skills_raw:
        raise CatalogValidationError("config/skills.yaml: skills mapping required")

    entries: dict[str, SkillCatalogEntry] = {}
    alias_to_canonical: dict[str, str] = {}
    for slug, row in skills_raw.items():
        key = str(slug).strip()
        if not key:
            raise CatalogValidationError("empty skill slug")
        if key in entries:
            raise CatalogValidationError(f"duplicate slug {key!r}")
        entry = _parse_entry(key, row)
        entries[key] = entry
        for alias in entry.aliases:
            if alias in entries or alias in alias_to_canonical:
                raise CatalogValidationError(
                    f"alias {alias!r} for {key!r} collides with another slug/alias"
                )
            alias_to_canonical[alias] = key

    provisional = SkillCatalog(entries=entries, alias_to_canonical=alias_to_canonical)
    absences: tuple[HostLocalSotAbsence, ...] = ()
    if validate_sot:
        _validate_sot_coverage(provisional, root)
        absences = _collect_host_local_absences(provisional, root)
    return SkillCatalog(
        entries=entries,
        alias_to_canonical=alias_to_canonical,
        host_local_absences=absences,
    )


@lru_cache(maxsize=1)
def get_skill_catalog() -> SkillCatalog:
    """Process-wide cached catalog (repo default path)."""
    return load_skill_catalog()


def clear_skill_catalog_cache() -> None:
    """Test helper — drop the cached catalog."""
    get_skill_catalog.cache_clear()
