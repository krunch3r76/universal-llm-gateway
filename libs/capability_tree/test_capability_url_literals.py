"""Production code must not spell the capabilities API prefix outside capability_urls."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.offline

_LITERAL = "/api/v1/capabilities"
_BASE_MODULE = Path("libs/capability_tree/capability_urls.py")
_SCAN_ROOTS = (
    Path("services/universal-stargate/systems/proxy/routers/api"),
    Path("services/universal-stargate/systems/pipeline/registry"),
    Path("libs/capability_tree"),
)


def _docstring_ranges(tree: ast.AST) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []

    def _maybe_docstring(body: list[ast.stmt]) -> None:
        if not body:
            return
        first = body[0]
        if not isinstance(first, ast.Expr):
            return
        value = first.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            ranges.append((value.lineno, value.end_lineno or value.lineno))

    if isinstance(tree, ast.Module):
        _maybe_docstring(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _maybe_docstring(node.body)
    return ranges


def _in_docstring(lineno: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= lineno <= end for start, end in ranges)


def _code_literal_hits(path: Path) -> list[tuple[int, str]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    doc_ranges = _docstring_ranges(tree)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _LITERAL in node.value and not _in_docstring(node.lineno, doc_ranges):
                hits.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    if _LITERAL in part.value and not _in_docstring(
                        node.lineno, doc_ranges
                    ):
                        hits.append((node.lineno, part.value))
    return hits


def test_capabilities_prefix_literal_only_in_base_module() -> None:
    """Fail when ``/api/v1/capabilities`` appears outside capability_urls (comments and docstrings exempt)."""
    repo_root = Path(__file__).resolve().parents[2]
    violations: list[str] = []
    for scan_root in _SCAN_ROOTS:
        root = repo_root / scan_root
        if not root.is_dir():
            pytest.fail(f"missing scan root: {scan_root}")
        for path in sorted(root.rglob("*.py")):
            if path.name.startswith("test_"):
                continue
            rel = path.relative_to(repo_root)
            if rel == _BASE_MODULE:
                continue
            for lineno, value in _code_literal_hits(path):
                violations.append(f"{rel}:{lineno}: {value!r}")
    assert not violations, "spell capability paths via capability_urls:\n" + "\n".join(
        violations
    )