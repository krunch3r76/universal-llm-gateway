"""MCP skills publish-set and delivery-enablement helpers (slice A)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from claude_bundles.catalog import SkillCatalog

PRIVILEGE_WIDENING_FIELDS: Final[tuple[str, ...]] = ("allowed-tools",)

_LIFE_MOUNT = "/mcp/life"
_CODE_MOUNT = "/mcp/code"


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
    """Return slugs published on *mount* when delivery is enabled on a row.

    ``/mcp/code`` always returns empty. Life includes enabled rows whose
    ``mcp_surface_required`` is not ``code``.
    """
    if mount not in (_LIFE_MOUNT, _CODE_MOUNT):
        raise ValueError(f"unknown mount {mount!r}")
    if mount == _CODE_MOUNT:
        return frozenset()
    return frozenset(
        slug
        for slug, entry in catalog.entries.items()
        if mcp_skills_delivery_enabled(entry)
        and entry.mcp_surface_required != "code"
    )
