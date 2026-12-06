"""SEP-2640 Skills extension on /mcp/life (blueprint V-1, V-3..V-7)."""

from __future__ import annotations

import hashlib
import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[3]
MCP_SERVER_DIR = REPO_ROOT / "services" / "mcp-server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT / "libs"))
sys.path.insert(0, str(REPO_ROOT / "services" / "universal-stargate"))

os.environ.setdefault("MCP_AUTH_TOKEN", "test-noop")
os.environ.setdefault("MCP_OAUTH_DISABLED", "1")
os.environ["PROJECT_ROOT"] = str(REPO_ROOT)
os.environ["FASTMCP_JSON_RESPONSE"] = "1"

from claude_bundles.bundle_description import parse_frontmatter  # noqa: E402
from claude_bundles.catalog import load_skill_catalog  # noqa: E402
from claude_bundles.delivery_loader import load_delivery_package  # noqa: E402
from claude_bundles.publish_set import publish_set  # noqa: E402
from dual_endpoint_http import (  # noqa: E402
    MCP_CODE_PATH,
    MCP_LIFE_PATH,
    build_dual_endpoint_app,
)
from fastmcp.skills._constants import (  # noqa: E402
    MAX_SKILL_BYTES,
    MAX_SKILL_FILES,
    SKILLS_EXTENSION_ID,
)
from skills_provider import (  # noqa: E402
    MCP_CODE_MOUNT,
    MCP_LIFE_MOUNT,
    build_life_skills_snapshot,
    build_skills_snapshot,
    repo_root,
)

pytestmark = pytest.mark.offline

_ACCEPT = "application/json, text/event-stream"


def test_repo_root_uses_project_root_when_catalog_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "skills.yaml").write_text("skills: {}\n", encoding="utf-8")
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    assert repo_root() == tmp_path.resolve()


def test_repo_root_falls_back_to_checkout_without_workspaces_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Container layout: PROJECT_ROOT is workspaces; catalog is under /app."""
    checkout = tmp_path / "app"
    (checkout / "config").mkdir(parents=True)
    (checkout / "config" / "skills.yaml").write_text("skills: {}\n", encoding="utf-8")
    workspaces = tmp_path / "data" / "project"
    workspaces.mkdir(parents=True)
    monkeypatch.setenv("PROJECT_ROOT", str(workspaces))
    monkeypatch.setattr("skills_provider._REPO_DEFAULT", checkout)
    assert repo_root() == checkout.resolve()
_MODERN = "2026-07-28"
_LIFE_PUBLISHED = frozenset(
    {"agent-bus-discipline", "mission-operator", "orchestration-lanes"}
)
_CODE_PUBLISHED = frozenset(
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


def _published_slugs(mount: str) -> frozenset[str]:
    catalog = load_skill_catalog(repo_root=REPO_ROOT, validate_sot=True)
    return publish_set(catalog, mount)
_DELIVERY_ROW = {
    "surface_class": "life_local",
    "mcp_surface_required": "none",
    "mcp_skills_delivery": True,
}


def _write_catalog(tmp_path: Path, skills: dict[str, dict[str, Any]]) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / "skills.yaml").write_text(
        yaml.safe_dump({"skills": skills}), encoding="utf-8"
    )


def _write_skill_sot(
    tmp_path: Path, slug: str, *, extra_fm: str = ""
) -> Path:
    path = tmp_path / ".claude" / "skills" / slug / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {slug}\ndescription: Test skill {slug}.\n"
        f"{extra_fm}---\n# Body\n\nContent.\n",
        encoding="utf-8",
    )
    return path


def _life_http_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    return TestClient(build_dual_endpoint_app(life_mcp, code_mcp))


def _modern_meta() -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": _MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def _rpc_params(**extra: Any) -> dict[str, Any]:
    return {"_meta": _modern_meta(), **extra}


def _headers(method: str, *, name: str | None = None) -> dict[str, str]:
    out = {
        "accept": _ACCEPT,
        "mcp-protocol-version": _MODERN,
        "mcp-method": method,
    }
    if name is not None:
        out["mcp-name"] = name
    return out


def _post_rpc(
    client: TestClient,
    mount: str,
    method: str,
    *,
    params: dict[str, Any] | None = None,
    req_id: int = 1,
) -> dict[str, Any]:
    response = client.post(
        f"{mount}/",
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params if params is not None else _rpc_params(),
        },
        headers=_headers(method),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "result" in payload, payload
    return payload["result"]


@pytest.fixture(scope="module")
def dual_app():
    from server import _build_server  # noqa: PLC0415

    life_mcp, _, _ = _build_server("life")
    code_mcp, _, _ = _build_server("code")
    app = build_dual_endpoint_app(life_mcp, code_mcp)
    return app


@pytest.fixture(scope="module")
def http_client(dual_app):
    with TestClient(dual_app) as client:
        yield client


def test_v1_both_mounts_declare_skills_with_directory_read_off(
    http_client: TestClient,
) -> None:
    life = _post_rpc(http_client, MCP_LIFE_PATH, "server/discover")
    code = _post_rpc(http_client, MCP_CODE_PATH, "server/discover", req_id=2)
    life_ext = (life.get("capabilities") or {}).get("extensions") or {}
    code_ext = (code.get("capabilities") or {}).get("extensions") or {}
    assert SKILLS_EXTENSION_ID in life_ext
    assert SKILLS_EXTENSION_ID in code_ext
    assert "resources" in (life.get("capabilities") or {})
    assert "resources" in (code.get("capabilities") or {})
    for ext in (life_ext, code_ext):
        skills_settings = ext[SKILLS_EXTENSION_ID]
        assert isinstance(skills_settings, dict)
        assert skills_settings.get("directoryRead", False) is False


def test_v1_publish_sets_match_catalog(http_client: TestClient) -> None:
    assert _published_slugs(MCP_LIFE_MOUNT) == _LIFE_PUBLISHED
    assert _published_slugs(MCP_CODE_MOUNT) == _CODE_PUBLISHED
    for mount, expected in (
        (MCP_LIFE_PATH, _LIFE_PUBLISHED),
        (MCP_CODE_PATH, _CODE_PUBLISHED),
    ):
        result = _post_rpc(
            http_client,
            mount,
            "skills/list",
            req_id=10 if mount == MCP_LIFE_PATH else 11,
        )
        uris = {row["uri"] for row in result["skills"]}
        assert uris == {f"skill://{slug}/SKILL.md" for slug in expected}


def test_v3_skills_list_pilot_uris_and_frontmatter(http_client: TestClient) -> None:
    result = _post_rpc(http_client, MCP_LIFE_PATH, "skills/list", req_id=3)
    listed = result["skills"]
    uris = {row["uri"] for row in listed}
    expected_uris = {f"skill://{slug}/SKILL.md" for slug in _LIFE_PUBLISHED}
    assert uris == expected_uris
    for row in listed:
        slug = row["uri"].removeprefix("skill://").removesuffix("/SKILL.md")
        package = load_delivery_package(REPO_ROOT, slug)
        fm, _ = parse_frontmatter(package["SKILL.md"].decode("utf-8"))
        assert row["frontmatter"] == fm


def test_v4_resources_read_match_manifest(http_client: TestClient) -> None:
    result = _post_rpc(http_client, MCP_LIFE_PATH, "skills/list", req_id=4)
    for entry in result["skills"]:
        for resource in entry["resources"]:
            uri = resource["uri"]
            response = http_client.post(
                f"{MCP_LIFE_PATH}/",
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "resources/read",
                    "params": _rpc_params(uri=uri),
                },
                headers=_headers("resources/read", name=uri),
            )
            assert response.status_code == 200, response.text
            read = response.json()["result"]
            blob = read["contents"][0]["text"]
            if isinstance(blob, str):
                raw = blob.encode("utf-8")
            else:
                raw = bytes(blob)
            assert len(raw) == resource["size"]
            digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
            assert digest == resource["digest"]


def test_v5_mcp_bytes_equal_loader() -> None:
    snapshot = build_life_skills_snapshot(REPO_ROOT)
    for slug, skill in snapshot.skills.items():
        loader = load_delivery_package(REPO_ROOT, slug)
        assert skill.files["SKILL.md"] == loader["SKILL.md"]


def _write_cursor_skill_sot(tmp_path: Path, slug: str) -> Path:
    path = tmp_path / ".cursor" / "skills" / slug / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {slug}\ndescription: Test skill {slug}.\n---\n# Body\n\nContent.\n",
        encoding="utf-8",
    )
    return path


def test_mount_isolation_code_surface_not_on_life(tmp_path: Path) -> None:
    _write_catalog(
        tmp_path,
        {
            "on-life": {
                "surface_class": "life_local",
                "mcp_surface_required": "none",
                "mcp_skills_delivery": True,
            },
            "code-only": {
                "surface_class": "cursor_only",
                "mcp_surface_required": "code",
                "mcp_skills_delivery": True,
            },
        },
    )
    _write_skill_sot(tmp_path, "on-life")
    _write_cursor_skill_sot(tmp_path, "code-only")
    life = build_skills_snapshot(tmp_path, MCP_LIFE_MOUNT)
    code = build_skills_snapshot(tmp_path, MCP_CODE_MOUNT)
    assert set(life.skills) == {"on-life"}
    assert set(code.skills) == {"on-life", "code-only"}


def test_code_only_delivery_skills_absent_from_life_publish_set() -> None:
    life = _published_slugs(MCP_LIFE_MOUNT)
    code = _published_slugs(MCP_CODE_MOUNT)
    code_only = frozenset(
        {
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
    assert code_only <= code
    assert code_only.isdisjoint(life)


def test_mount_isolation_life_delivery_skills_on_both_mounts(
    http_client: TestClient,
) -> None:
    life = _post_rpc(http_client, MCP_LIFE_PATH, "skills/list", req_id=30)
    code = _post_rpc(http_client, MCP_CODE_PATH, "skills/list", req_id=31)
    life_uris = {row["uri"] for row in life["skills"]}
    code_uris = {row["uri"] for row in code["skills"]}
    for slug in _LIFE_PUBLISHED:
        uri = f"skill://{slug}/SKILL.md"
        assert uri in life_uris
        assert uri in code_uris
    code_list = _post_rpc(http_client, MCP_CODE_PATH, "skills/list", req_id=32)
    code_only_uris = {
        f"skill://{slug}/SKILL.md"
        for slug in (
            "conductor",
            "handoff-packet-authoring",
            "dispatch-report-discipline",
            "dispatch-shape",
            "fs",
            "lane-act-gates",
            "lean-dispatch",
            "service-lifecycle",
        )
    }
    code_uris = {row["uri"] for row in code_list["skills"]}
    assert code_only_uris <= code_uris
    life_list = _post_rpc(http_client, MCP_LIFE_PATH, "skills/list", req_id=33)
    assert "skill://conductor/SKILL.md" not in {r["uri"] for r in life_list["skills"]}


def test_v6_unknown_uris_fail_closed(http_client: TestClient) -> None:
    uris = (
        "skill://build-pipeline/SKILL.md",
        "skill://not-in-pilot-at-all/SKILL.md",
    )
    reference: dict[str, Any] | None = None
    req_id = 6
    for uri in uris:
        for method, use_name in (
            ("resources/read", True),
            ("skills/get", False),
        ):
            headers = _headers(method, name=uri if use_name else None)
            response = http_client.post(
                f"{MCP_LIFE_PATH}/",
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": _rpc_params(uri=uri),
                },
                headers=headers,
            )
            payload = response.json()
            err = payload.get("error", {})
            assert err.get("code") == -32602, payload
            if reference is None:
                reference = err
            else:
                assert err.get("code") == reference.get("code")
            req_id += 1


def test_v7_violation_excludes_slug_without_stopping_mount(tmp_path: Path) -> None:
    good = "good-skill"
    bad = "bad-priv"
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "skills.yaml").write_text(
        yaml.safe_dump(
            {
                "skills": {
                    good: {
                        "surface_class": "life_local",
                        "mcp_surface_required": "none",
                        "mcp_skills_delivery": True,
                    },
                    bad: {
                        "surface_class": "life_local",
                        "mcp_surface_required": "none",
                        "mcp_skills_delivery": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    def write_sot(slug: str, extra_fm: str = "") -> None:
        path = tmp_path / ".claude" / "skills" / slug / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(
            f"---\nname: {slug}\ndescription: Test skill {slug} for admission.\n"
            f"{extra_fm}---\n# Body\n\nContent for {slug}.\n",
            encoding="utf-8",
        )

    write_sot(good)
    write_sot(bad, "allowed-tools: Bash\n")

    from claude_bundles.catalog import load_skill_catalog  # noqa: PLC0415

    catalog = load_skill_catalog(
        path=cfg / "skills.yaml", repo_root=tmp_path, validate_sot=False
    )
    assert publish_set(catalog, "/mcp/life") == frozenset({good, bad})
    snapshot = build_life_skills_snapshot(tmp_path, catalog=catalog)
    assert good in snapshot.skills
    assert bad not in snapshot.skills
    assert any("S-6" in line for line in snapshot.exclusions), snapshot.exclusions


def test_v7_name_mismatch_excluded(tmp_path: Path) -> None:
    slug = "name-bad"
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "skills.yaml").write_text(
        yaml.safe_dump(
            {
                "skills": {
                    slug: {
                        "surface_class": "life_local",
                        "mcp_surface_required": "none",
                        "mcp_skills_delivery": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    path = tmp_path / ".claude" / "skills" / slug / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "---\nname: other-name\ndescription: Mismatch test skill.\n---\n# X\n",
        encoding="utf-8",
    )
    from claude_bundles.catalog import load_skill_catalog  # noqa: PLC0415

    catalog = load_skill_catalog(
        path=cfg / "skills.yaml", repo_root=tmp_path, validate_sot=False
    )
    snapshot = build_life_skills_snapshot(tmp_path, catalog=catalog)
    assert slug not in snapshot.skills
    assert any("S-4" in line for line in snapshot.exclusions)


def test_f1_malformed_catalog_life_mount_empty_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "skills.yaml").write_text(
        "skills:\n  broken: not-a-mapping\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    with caplog.at_level(logging.ERROR):
        with _life_http_client(monkeypatch, tmp_path) as client:
            tools = _post_rpc(client, MCP_LIFE_PATH, "tools/list", req_id=20)
            assert "tools" in tools
            listed = _post_rpc(client, MCP_LIFE_PATH, "skills/list", req_id=21)
            assert listed["skills"] == []
    assert any("mcp.skills.publish.failed" in rec.message for rec in caplog.records)


def test_f2_symlink_skill_md_excluded_mount_lists_remaining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good, bad = "good-skill", "symlink-skill"
    _write_catalog(
        tmp_path,
        {good: dict(_DELIVERY_ROW), bad: dict(_DELIVERY_ROW)},
    )
    _write_skill_sot(tmp_path, good)
    bad_dir = tmp_path / ".claude" / "skills" / bad
    bad_dir.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\nname: symlink-skill\ndescription: Outside target.\n---\n# X\n",
        encoding="utf-8",
    )
    os.symlink(outside, bad_dir / "SKILL.md")
    with _life_http_client(monkeypatch, tmp_path) as client:
        result = _post_rpc(client, MCP_LIFE_PATH, "skills/list", req_id=22)
    uris = {row["uri"] for row in result["skills"]}
    assert uris == {f"skill://{good}/SKILL.md"}


def test_f2_oversize_skill_excluded(tmp_path: Path) -> None:
    slug = "oversize-skill"
    _write_catalog(tmp_path, {slug: dict(_DELIVERY_ROW)})
    skill_dir = tmp_path / ".claude" / "skills" / slug
    skill_dir.mkdir(parents=True)
    _write_skill_sot(tmp_path, slug)
    (skill_dir / "big.bin").write_bytes(b"x" * (MAX_SKILL_BYTES + 1))
    from claude_bundles.catalog import load_skill_catalog  # noqa: PLC0415

    catalog = load_skill_catalog(
        path=tmp_path / "config" / "skills.yaml",
        repo_root=tmp_path,
        validate_sot=False,
    )
    snapshot = build_life_skills_snapshot(tmp_path, catalog=catalog)
    assert slug not in snapshot.skills
    assert any("S-8" in line and slug in line for line in snapshot.exclusions)


def test_f2_too_many_files_excluded(tmp_path: Path) -> None:
    slug = "many-files-skill"
    _write_catalog(tmp_path, {slug: dict(_DELIVERY_ROW)})
    skill_dir = tmp_path / ".claude" / "skills" / slug
    skill_dir.mkdir(parents=True)
    _write_skill_sot(tmp_path, slug)
    for i in range(MAX_SKILL_FILES):
        (skill_dir / f"extra-{i}.txt").write_text("x", encoding="utf-8")
    from claude_bundles.catalog import load_skill_catalog  # noqa: PLC0415

    catalog = load_skill_catalog(
        path=tmp_path / "config" / "skills.yaml",
        repo_root=tmp_path,
        validate_sot=False,
    )
    snapshot = build_life_skills_snapshot(tmp_path, catalog=catalog)
    assert slug not in snapshot.skills
    assert any("S-8" in line and "files" in line for line in snapshot.exclusions)


def test_f2_symlink_skill_root_excluded_mount_lists_remaining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good, bad = "good-skill", "symlink-root-skill"
    _write_catalog(
        tmp_path,
        {good: dict(_DELIVERY_ROW), bad: dict(_DELIVERY_ROW)},
    )
    _write_skill_sot(tmp_path, good)
    outside = tmp_path / "outside_skill_root"
    outside.mkdir()
    (outside / "SKILL.md").write_text(
        "---\nname: symlink-root-skill\ndescription: Outside via root symlink.\n---\n# X\n",
        encoding="utf-8",
    )
    link = tmp_path / ".claude" / "skills" / bad
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, link)
    with _life_http_client(monkeypatch, tmp_path) as client:
        result = _post_rpc(client, MCP_LIFE_PATH, "skills/list", req_id=23)
    uris = {row["uri"] for row in result["skills"]}
    assert uris == {f"skill://{good}/SKILL.md"}


def test_f2_nested_symlink_dir_excluded(tmp_path: Path) -> None:
    slug = "nested-symlink-dir"
    _write_catalog(tmp_path, {slug: dict(_DELIVERY_ROW)})
    _write_skill_sot(tmp_path, slug)
    skill_dir = tmp_path / ".claude" / "skills" / slug
    outside = tmp_path / "outside_subdir"
    outside.mkdir()
    (outside / "note.txt").write_text("x", encoding="utf-8")
    os.symlink(outside, skill_dir / "refs")
    from claude_bundles.catalog import load_skill_catalog  # noqa: PLC0415

    catalog = load_skill_catalog(
        path=tmp_path / "config" / "skills.yaml",
        repo_root=tmp_path,
        validate_sot=False,
    )
    snapshot = build_life_skills_snapshot(tmp_path, catalog=catalog)
    assert slug not in snapshot.skills
    assert any("S-8" in line and "refs" in line for line in snapshot.exclusions)
