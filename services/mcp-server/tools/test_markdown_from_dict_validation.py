"""Hermetic from_dict validation — fail closed before durable write."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from fastmcp import FastMCP
from markdown_sections import sections_to_dict

from tools.markdown_tool import register_markdown_tools

pytestmark = pytest.mark.offline

_SENTINEL = "# sentinel\n\nunchanged body\n"
_INVALID_NESTED = json.dumps({"Parent": {"Child": ["bad"]}})
_27311_SHAPE = json.dumps(
    {
        "title": "Boot catalog verification 27311",
        "sections": [{"heading": "Ignored", "body": "dropped"}],
    }
)
_VALID_TREE = json.dumps(
    {
        "_preamble": "Sketch preamble\n",
        "Title": {
            "_content": "Title intro\n",
            "Section One": "first body\n",
            "Section Two": "second body\n",
        },
    }
)


@pytest.fixture
def md_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("tools.markdown_tool._FILES_ROOT", tmp_path)
    monkeypatch.setattr("tools.markdown_tool.record", lambda *_a, **_k: None)
    mcp = FastMCP("test-from-dict-validation")
    register_markdown_tools(mcp)
    tools = asyncio.run(mcp.list_tools())
    fn = next(t for t in tools if t.name == "markdown").fn
    return fn, tmp_path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_invalid_nested_absent_path_stays_absent(md_tool) -> None:
    fn, root = md_tool
    rel = "notes/new-from-dict.md"
    assert not (root / rel).exists()
    out = fn(
        op="from_dict",
        path=rel,
        sandbox="cortex",
        content=_INVALID_NESTED,
    )
    assert "error" in out
    assert "Parent.Child" in out["error"] or "Child" in out["error"]
    assert not (root / rel).exists()


def test_invalid_nested_sentinel_unchanged(md_tool) -> None:
    fn, root = md_tool
    rel = "notes/sentinel.md"
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_SENTINEL, encoding="utf-8")
    digest_before = _sha256(target)
    out = fn(
        op="from_dict",
        path=rel,
        sandbox="cortex",
        content=_INVALID_NESTED,
    )
    assert "error" in out
    assert target.read_text(encoding="utf-8") == _SENTINEL
    assert _sha256(target) == digest_before


def test_valid_tree_writes_and_readback(md_tool) -> None:
    fn, root = md_tool
    rel = "notes/sketch-valid.md"
    out = fn(
        op="from_dict",
        path=rel,
        sandbox="cortex",
        content=_VALID_TREE,
    )
    assert out.get("status") == "written"
    assert out.get("chars", 0) > 0
    text = (root / rel).read_text(encoding="utf-8")
    data = sections_to_dict(text)
    assert "Title" in data
    assert "Section One" in data["Title"]
    assert "first body" in data["Title"]["Section One"].strip()
    assert data.get("_preamble", "").strip().startswith("Sketch preamble")


def test_27311_shape_errors_without_write(md_tool) -> None:
    fn, root = md_tool
    rel = "notes/27311-shape.md"
    assert not (root / rel).exists()
    out = fn(
        op="from_dict",
        path=rel,
        sandbox="cortex",
        content=_27311_SHAPE,
    )
    assert "error" in out
    assert "sections" in out["error"]
    assert not (root / rel).exists()
