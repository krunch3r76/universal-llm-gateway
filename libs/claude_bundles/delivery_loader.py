"""Load rendered SKILL.md bytes for MCP skills delivery (no staging reads)."""

from __future__ import annotations

from pathlib import Path

from claude_bundles.catalog import load_skill_catalog
from claude_bundles.resolver import render_bundle


def load_delivery_package(repo: Path, slug: str) -> dict[str, bytes]:
    """Return rendered bundle bytes for *slug* from catalog SOT only.

    Args:
        repo: Repository root (fixture or real tree).
        slug: Canonical skill slug.

    Returns:
        Mapping with a single ``SKILL.md`` key holding UTF-8 rendered bytes.

    Raises:
        CatalogValidationError: When the catalog or row is invalid.
        FileNotFoundError: When SOT path does not exist.
        KeyError: When *slug* is absent from the catalog.
    """
    catalog = load_skill_catalog(
        path=repo / "config" / "skills.yaml",
        repo_root=repo,
        validate_sot=False,
    )
    sot_path, _ = catalog.resolve_sot(slug, repo)
    raw = sot_path.read_text(encoding="utf-8")
    rendered = render_bundle(slug, raw)
    return {"SKILL.md": rendered.encode("utf-8")}
