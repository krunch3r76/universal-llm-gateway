"""Tests for delivery_loader and publish_set (slice A)."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_bundles.catalog import CatalogValidationError, load_skill_catalog
from claude_bundles.delivery_loader import load_delivery_package
from claude_bundles.publish_set import (
    PRIVILEGE_WIDENING_FIELDS,
    delivery_publishes_on_mount,
    mcp_skills_delivery_enabled,
    privilege_widening,
    publish_set,
)
from claude_bundles.resolver import render_bundle
from claude_bundles.staging_paths import shared_sync_bundle_dir

_PKG = Path(__file__).resolve().parent
_REPO = _PKG.parents[1]

_FORBIDDEN_ROOTS = frozenset({"services", "mcp", "fastmcp"})
_LOADER_FORBIDDEN = frozenset(
    {
        "claude_bundles.staging_paths",
        "claude_bundles.customize_upload_bytes",
        "claude_bundles.skills_api",
    }
)


def _write_minimal_catalog(
    repo: Path, slug: str, *, surface: str = "life_local"
) -> None:
    cfg = repo / "config"
    cfg.mkdir(parents=True)
    (cfg / "skills.yaml").write_text(
        textwrap.dedent(
            f"""\
            skills:
              {slug}:
                surface_class: {surface}
                mcp_surface_required: none
            """
        ),
        encoding="utf-8",
    )


def _write_life_sot(repo: Path, slug: str, body: str) -> None:
    path = repo / ".claude" / "skills" / slug / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"---\nname: {slug}\ndescription: Test skill for delivery loader.\n---\n"
        f"{body}\n",
        encoding="utf-8",
    )


def test_load_delivery_package_deterministic(tmp_path: Path) -> None:
    slug = "probe-skill"
    _write_minimal_catalog(tmp_path, slug)
    _write_life_sot(tmp_path, slug, "# Probe\n\nSame bytes.\n")
    first = load_delivery_package(tmp_path, slug)
    second = load_delivery_package(tmp_path, slug)
    assert first == second
    assert set(first) == {"SKILL.md"}


def test_load_delivery_package_ignores_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = "ignore-stage"
    _write_minimal_catalog(tmp_path, slug, surface="shared_sync")
    sot = tmp_path / ".cursor" / "skills" / slug / "SKILL.md"
    sot.parent.mkdir(parents=True)
    sot.write_text(
        f"---\nname: {slug}\ndescription: SOT body for staging ignore test.\n---\n"
        "# Truth\n\nFrom SOT.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_AI_SKILLS_STAGING", str(tmp_path / "staging"))
    staged = shared_sync_bundle_dir(slug) / "SKILL.md"
    staged.parent.mkdir(parents=True)
    staged.write_text(
        "---\nname: wrong\ndescription: Staging lie.\n---\n# Staged\n",
        encoding="utf-8",
    )
    raw = sot.read_text(encoding="utf-8")
    expected = render_bundle(slug, raw).encode("utf-8")
    assert load_delivery_package(tmp_path, slug)["SKILL.md"] == expected


def test_load_delivery_package_two_repos_same_slug_differ(tmp_path: Path) -> None:
    slug = "iso-slug"
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    _write_minimal_catalog(repo_a, slug)
    _write_minimal_catalog(repo_b, slug)
    _write_life_sot(repo_a, slug, "# Repo A\n")
    _write_life_sot(repo_b, slug, "# Repo B\n")
    map_a = load_delivery_package(repo_a, slug)
    map_b = load_delivery_package(repo_b, slug)
    assert map_a != map_b


def test_publish_set_disabled_delivery_is_empty() -> None:
    catalog = SimpleNamespace(entries={})
    assert publish_set(catalog, "/mcp/life") == frozenset()  # type: ignore[arg-type]
    assert publish_set(catalog, "/mcp/code") == frozenset()  # type: ignore[arg-type]


def test_publish_set_life_excludes_code_surface() -> None:
    catalog = SimpleNamespace(
        entries={
            "life-ok": SimpleNamespace(
                slug="life-ok",
                mcp_surface_required="life",
                mcp_skills_delivery=True,
            ),
            "code-leak": SimpleNamespace(
                slug="code-leak",
                mcp_surface_required="code",
                mcp_skills_delivery=True,
            ),
        }
    )
    assert publish_set(catalog, "/mcp/life") == frozenset({"life-ok"})  # type: ignore[arg-type]


def test_publish_set_code_includes_life_and_code_surfaces() -> None:
    catalog = SimpleNamespace(
        entries={
            "life-ok": SimpleNamespace(
                slug="life-ok",
                mcp_surface_required="life",
                mcp_skills_delivery=True,
            ),
            "code-only": SimpleNamespace(
                slug="code-only",
                mcp_surface_required="code",
                mcp_skills_delivery=True,
            ),
        }
    )
    assert publish_set(catalog, "/mcp/code") == frozenset(  # type: ignore[arg-type]
        {"life-ok", "code-only"}
    )


def test_publish_set_code_mount_excludes_life_only_when_not_admitted() -> None:
    catalog = SimpleNamespace(
        entries={
            "code-only": SimpleNamespace(
                slug="code-only",
                mcp_surface_required="code",
                mcp_skills_delivery=True,
            ),
        }
    )
    assert publish_set(catalog, "/mcp/life") == frozenset()  # type: ignore[arg-type]


def test_privilege_widening_detects_allowed_tools() -> None:
    assert privilege_widening({"allowed-tools": "x"})
    assert not privilege_widening({"name": "x"})
    assert PRIVILEGE_WIDENING_FIELDS == ("allowed-tools",)


def test_mcp_skills_delivery_enabled_defaults_disabled() -> None:
    bare = SimpleNamespace(slug="x", mcp_surface_required="none")
    assert mcp_skills_delivery_enabled(bare) is False
    explicit_off = SimpleNamespace(
        slug="x", mcp_surface_required="none", mcp_skills_delivery=False
    )
    assert mcp_skills_delivery_enabled(explicit_off) is False
    catalog = load_skill_catalog(repo_root=_REPO, validate_sot=False)
    pilot = frozenset(
        {
            "agent-bus-discipline",
            "mission-operator",
            "orchestration-lanes",
            "conductor",
            "handoff-packet-authoring",
            "dispatch-report-discipline",
            "dispatch-shape",
            "fs",
            "lane-act-gates",
            "lean-dispatch",
            "service-lifecycle",
        }
    )
    for slug, entry in catalog.entries.items():
        expected = slug in pilot
        assert mcp_skills_delivery_enabled(entry) is expected, slug


def test_mcp_skills_delivery_enabled_rejects_str() -> None:
    bad = SimpleNamespace(
        slug="x", mcp_surface_required="none", mcp_skills_delivery="off"
    )
    with pytest.raises(TypeError):
        mcp_skills_delivery_enabled(bad)


def test_publish_set_list_delivery_restricts_to_code_mount() -> None:
    catalog = SimpleNamespace(
        entries={
            "code-only-row": SimpleNamespace(
                slug="code-only-row",
                mcp_surface_required="life",
                mcp_skills_delivery=frozenset({"code"}),
            ),
        }
    )
    assert publish_set(catalog, "/mcp/life") == frozenset()  # type: ignore[arg-type]
    assert publish_set(catalog, "/mcp/code") == frozenset({"code-only-row"})  # type: ignore[arg-type]


def test_publish_set_list_cannot_widen_beyond_tier() -> None:
    catalog = SimpleNamespace(
        entries={
            "code-tier": SimpleNamespace(
                slug="code-tier",
                mcp_surface_required="code",
                mcp_skills_delivery=frozenset({"life"}),
            ),
        }
    )
    assert publish_set(catalog, "/mcp/life") == frozenset()  # type: ignore[arg-type]
    assert publish_set(catalog, "/mcp/code") == frozenset()  # type: ignore[arg-type]


def test_publish_set_false_and_true_unchanged() -> None:
    catalog = SimpleNamespace(
        entries={
            "off": SimpleNamespace(
                slug="off",
                mcp_surface_required="life",
                mcp_skills_delivery=False,
            ),
            "all-admitted": SimpleNamespace(
                slug="all-admitted",
                mcp_surface_required="life",
                mcp_skills_delivery=True,
            ),
        }
    )
    assert publish_set(catalog, "/mcp/life") == frozenset({"all-admitted"})  # type: ignore[arg-type]
    assert publish_set(catalog, "/mcp/code") == frozenset({"all-admitted"})  # type: ignore[arg-type]


def test_delivery_publishes_on_mount_matches_repo_catalog() -> None:
    catalog = load_skill_catalog(repo_root=_REPO, validate_sot=False)
    life = publish_set(catalog, "/mcp/life")
    code = publish_set(catalog, "/mcp/code")
    assert life == frozenset(
        {"agent-bus-discipline", "mission-operator", "orchestration-lanes"}
    )
    assert code == frozenset(
        {
            "agent-bus-discipline",
            "mission-operator",
            "orchestration-lanes",
            "conductor",
            "handoff-packet-authoring",
            "dispatch-report-discipline",
            "dispatch-shape",
            "fs",
            "lane-act-gates",
            "lean-dispatch",
            "service-lifecycle",
        }
    )
    for slug in code - life:
        entry = catalog.entries[slug]
        assert delivery_publishes_on_mount(entry, "/mcp/code")
        assert not delivery_publishes_on_mount(entry, "/mcp/life")


def test_mcp_skills_delivery_invalid_mount_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "skills.yaml").write_text(
        "skills:\n"
        "  bad:\n"
        "    surface_class: shared_sync\n"
        "    mcp_surface_required: life\n"
        "    mcp_skills_delivery: [cursor]\n",
        encoding="utf-8",
    )
    with pytest.raises(
        CatalogValidationError, match="illegal mcp_skills_delivery mount"
    ):
        load_skill_catalog(
            path=cfg / "skills.yaml", repo_root=tmp_path, validate_sot=False
        )


def _module_import_roots(module_name: str) -> set[str]:
    path = _PKG / f"{module_name}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
            if node.level and node.module.startswith("claude_bundles."):
                roots.add(node.module)
    return roots


def test_delivery_modules_import_isolation() -> None:
    loader_roots = _module_import_roots("delivery_loader")
    publish_roots = _module_import_roots("publish_set")
    assert not (loader_roots & _FORBIDDEN_ROOTS)
    assert not (publish_roots & _FORBIDDEN_ROOTS)
    loader_text = (_PKG / "delivery_loader.py").read_text(encoding="utf-8")
    for forbidden in _LOADER_FORBIDDEN:
        assert forbidden not in loader_text
