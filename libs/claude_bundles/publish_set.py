"""MCP skills publish-set and delivery-enablement helpers (slice A)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from claude_bundles.catalog import McpSurface, SkillCatalog

PRIVILEGE_WIDENING_FIELDS: Final[tuple[str, ...]] = ("allowed-tools",)

_LIFE_MOUNT = "/mcp/life"
_CODE_MOUNT = "/mcp/code"


def mount_admits_mcp_surface(mount: str, required: McpSurface) -> bool:
    """Whether *mount* can serve a skill whose row requires *required*.

    Semantics from ``config/skills.yaml``: runtime MCP compatibility
    (code ⊇ life ⊇ none). ``none`` is mount-agnostic; ``life`` needs the life
    or code connector; ``code`` needs the code connector only.
    """
    if mount not in (_LIFE_MOUNT, _CODE_MOUNT):
        raise ValueError(f"unknown mount {mount!r}")
    if required == "none":
        return True
    if required == "life":
        return mount in (_LIFE_MOUNT, _CODE_MOUNT)
    if required == "code":
        return mount == _CODE_MOUNT
    raise ValueError(f"unknown mcp_surface_required {required!r}")


def mcp_skills_delivery_enabled(entry: object) -> bool:
    """True only when ``mcp_skills_delivery`` is explicitly boolean ``True``.

    A missing attribute or ``False`` means disabled. Non-boolean values raise
    ``TypeError`` (no delivery value-name strings).
    """
    val = getattr(entry, "mcp_skills_delivery", False)
    if isinstance(val, bool):
        return val
    raise TypeError(
        f"mcp_skills_delivery must be bool, got {type(val).__name__}"
    )


def privilege_widening(frontmatter: Mapping[str, object]) -> bool:
    """True when any privilege-widening frontmatter field is present."""
    return any(key in frontmatter for key in PRIVILEGE_WIDENING_FIELDS)


def publish_set(catalog: SkillCatalog, mount: str) -> frozenset[str]:
    """Return slugs published on *mount* when delivery is enabled on a row."""
    if mount not in (_LIFE_MOUNT, _CODE_MOUNT):
        raise ValueError(f"unknown mount {mount!r}")
    return frozenset(
        slug
        for slug, entry in catalog.entries.items()
        if mcp_skills_delivery_enabled(entry)
        and mount_admits_mcp_surface(mount, entry.mcp_surface_required)
    )
