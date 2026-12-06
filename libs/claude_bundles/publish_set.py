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


def _mount_short_name(mount: str) -> str:
    if mount == _LIFE_MOUNT:
        return "life"
    if mount == _CODE_MOUNT:
        return "code"
    raise ValueError(f"unknown mount {mount!r}")


def mcp_skills_delivery_enabled(entry: object) -> bool:
    """True when delivery is on (``True`` or a non-empty mount list).

    ``False`` or a missing attribute means disabled. Invalid types raise
    ``TypeError``.
    """
    val = getattr(entry, "mcp_skills_delivery", False)
    if val is False:
        return False
    if val is True:
        return True
    if isinstance(val, frozenset):
        return bool(val)
    raise TypeError(
        f"mcp_skills_delivery must be bool or frozenset, got {type(val).__name__}"
    )


def delivery_publishes_on_mount(entry: object, mount: str) -> bool:
    """Whether *entry* publishes on *mount* given delivery flag and surface tier."""
    val = getattr(entry, "mcp_skills_delivery", False)
    if val is False:
        return False
    required = getattr(entry, "mcp_surface_required", "none")
    if not mount_admits_mcp_surface(mount, required):  # type: ignore[arg-type]
        return False
    if val is True:
        return True
    if isinstance(val, frozenset):
        return _mount_short_name(mount) in val
    raise TypeError(
        f"mcp_skills_delivery must be bool or frozenset, got {type(val).__name__}"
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
        if delivery_publishes_on_mount(entry, mount)
    )
