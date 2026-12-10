"""Operation-level projection for tool_search exact lookup and dispatch errors.

Derives required/optional args, types, defaults, dispatch examples, and effects
from the same ``(description, schema)`` tuples captured in ``overflow_metadata``.
"""

from __future__ import annotations

import json
import re
from typing import Any

from tool_search_matcher import (
    _OPS_LINE_RE,
    _extract_ops_and_required_args,
    _render_dispatch_template,
    _tokenize,
)

_MARKDOWN_FROM_DICT_EXAMPLE = (
    'dispatch(tool="markdown", arguments=\'{"op":"from_dict",'
    '"sandbox":"cortex","path":"notes/tmp/<disposable>/structured-note.md",'
    '"content":"{\\"Title\\":{\\"Purpose\\":\\"A body\\",\\"Result\\":\\"Another body\\"}}"}\')'
)

_MARKDOWN_CONTENT_NOTE = (
    "JSON string encoding a heading tree: top-level keys become # headings; "
    "nested dicts become deeper headings. Optional string _content holds parent "
    "body before child headings; optional _preamble only at document root. "
    "Unsupported value types (arrays, numbers, booleans, null) are rejected "
    "before write with a field-path error (validate_heading_tree)."
)

_SANDBOX_PRACTICE_NOTE = {
    "required_in_practice": True,
    "accepted_values": ["cortex", "workspaces"],
    "served_default": 'context (rejected at runtime — use cortex or workspaces)',
}


def schema_has_op_selector(schema: dict[str, Any] | None) -> bool:
    props = (schema or {}).get("properties", {}) or {}
    return any(k in props for k in ("op", "tool", "action", "operation"))


def _op_enum_from_schema(schema: dict[str, Any] | None) -> list[str]:
    props = (schema or {}).get("properties", {}) or {}
    for selector in ("op", "tool", "action", "operation"):
        enum = (props.get(selector) or {}).get("enum")
        if enum:
            return list(enum)
    return []


def parse_exact_selection(
    query: str,
    manifest_names: set[str],
    *,
    entry_ops: dict[str, list[str]],
    overflow_metadata: dict[str, tuple[str, dict[str, Any]]],
) -> tuple[str | None, str | None]:
    """Return ``(tool_name, op)`` when the query is an exact manifest selection."""
    tokens = _tokenize(query)
    token_set = set(tokens)
    name_hits = sorted(n for n in manifest_names if n in token_set)
    if len(name_hits) != 1:
        return None, None
    name = name_hits[0]
    _desc, schema = overflow_metadata.get(name, ("", {}))
    ops = entry_ops.get(name) or _op_enum_from_schema(schema)
    if schema_has_op_selector(schema):
        op_hits = sorted(o for o in ops if o in token_set)
        if len(op_hits) != 1:
            return None, None
        return name, op_hits[0]
    return name, None


def _wire_type(prop: dict[str, Any]) -> str:
    if not prop:
        return "any"
    if "enum" in prop:
        return "enum"
    t = prop.get("type")
    if isinstance(t, list):
        return "|".join(str(x) for x in t)
    return str(t or "any")


def _arg_projection(
    name: str,
    prop: dict[str, Any] | None,
    *,
    required: bool,
    tool_name: str,
    op: str | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"name": name, "required": required, "type": _wire_type(prop or {})}
    if prop and "default" in prop:
        row["schema_default"] = prop["default"]
    if tool_name == "markdown" and name == "sandbox":
        row.update(_SANDBOX_PRACTICE_NOTE)
    if tool_name == "markdown" and op == "from_dict" and name == "content":
        row["structure"] = _MARKDOWN_CONTENT_NOTE
    if prop and prop.get("enum"):
        row["enum"] = prop["enum"]
    return row


def _ops_row_membership(
    description: str, op: str | None
) -> tuple[list[str], list[str]] | None:
    """Return required/optional arg names from an Operations docstring row."""
    if not op:
        return None
    in_ops = False
    for raw in (description or "").splitlines():
        low = raw.strip().lower()
        if low.startswith(("operations:", "standard ops:", "ops:")):
            in_ops = True
            continue
        if not in_ops:
            continue
        if not raw.strip():
            continue
        m = _OPS_LINE_RE.match(raw)
        if not m or m.group(1) != op:
            continue
        required: list[str] = []
        optional: list[str] = []
        for part in m.group(2).split(","):
            arg = part.strip()
            if not arg or arg == "...":
                continue
            if arg.endswith("?"):
                optional.append(arg[:-1].strip())
            else:
                required.append(arg)
        return required, optional
    return None


def _destination_and_effect(
    tool_name: str, op: str | None, *, schema: dict[str, Any]
) -> tuple[str, str]:
    if tool_name == "markdown" and op == "from_dict":
        return (
            "cortex:// or workspaces:// relative path via sandbox + path",
            "Creates or replaces the whole markdown file from the heading-tree JSON",
        )
    if tool_name == "read_file":
        return (
            "Sandboxed project/files mount (relative path under tool root)",
            "Read-only: returns file text or base64 payload; does not mutate",
        )
    if tool_name == "markdown":
        return ("sandbox + path", "Section-level markdown read/write per op")
    return ("per tool sandbox rules", "see tool docstring")


def render_dispatch_template_for_op(
    tool_name: str,
    schema: dict[str, Any],
    ops: list[str],
    op: str | None,
) -> str:
    if tool_name == "markdown" and op == "from_dict":
        return _MARKDOWN_FROM_DICT_EXAMPLE
    if tool_name == "read_file":
        return 'dispatch(tool="read_file", arguments=\'{"path":"documents/notes.md"}\')'
    sample = op or (ops[0] if ops else "list")
    return _render_dispatch_template(tool_name, schema, [sample] if sample else ops)


def project_operation_help(
    tool_name: str,
    op: str | None,
    description: str,
    schema: dict[str, Any],
    *,
    manifest_ops: list[str] | None = None,
) -> dict[str, Any] | None:
    """Build structured ``operation_help`` for one tool or tool+op selection."""
    ops, _req_by_op = _extract_ops_and_required_args(description, schema)
    if manifest_ops:
        ops = manifest_ops
    if op and ops and op not in ops:
        if op not in _op_enum_from_schema(schema):
            return None
    props = (schema or {}).get("properties", {}) or {}
    schema_required = set((schema or {}).get("required", []) or [])
    ops_row = _ops_row_membership(description, op)
    authority = "operations_row+served_schema" if ops_row else "served_schema"
    required_names: list[str]
    optional_names: list[str]
    if ops_row:
        required_names, optional_names = ops_row
        authority = "operations_row+served_schema"
    else:
        required_names = [k for k in props if k in schema_required]
        optional_names = [k for k in props if k not in schema_required]
    if tool_name == "markdown" and op == "from_dict" and "sandbox" not in required_names:
        required_names = ["sandbox", *required_names]
        optional_names = [n for n in optional_names if n != "sandbox"]
    required = [
        _arg_projection(n, props.get(n), required=True, tool_name=tool_name, op=op)
        for n in required_names
        if n in props or n == "sandbox"
    ]
    optional = [
        _arg_projection(n, props.get(n), required=False, tool_name=tool_name, op=op)
        for n in optional_names
        if n in props and n not in required_names
    ]
    dest, effect = _destination_and_effect(tool_name, op, schema=schema)
    template = render_dispatch_template_for_op(tool_name, schema, ops, op)
    out: dict[str, Any] = {
        "tool": tool_name,
        "authority": authority,
        "destination": dest,
        "effect": effect,
        "required_args": required,
        "optional_args": optional,
        "dispatch_template": template,
        "example": template,
    }
    if op:
        out["op"] = op
    if not required and not optional:
        return None
    return out


def operation_help_has_typed_arg(help_doc: dict[str, Any]) -> bool:
    for bucket in ("required_args", "optional_args"):
        for row in help_doc.get(bucket) or []:
            if row.get("type") and row.get("name"):
                return True
    return False


def attach_operation_help_to_dispatch_envelope(
    envelope: dict[str, Any],
    tool: str,
    parsed: dict[str, Any] | None,
    overflow_metadata: dict[str, tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Add sibling ``operation_help`` on dispatch error paths only."""
    if not isinstance(parsed, dict):
        return envelope
    op = parsed.get("op")
    if not isinstance(op, str) or not op:
        return envelope
    result = envelope.get("result")
    if not isinstance(result, dict) or "error" not in result:
        return envelope
    desc, schema = overflow_metadata.get(tool, ("", {}))
    help_doc = project_operation_help(tool, op, desc, schema)
    if help_doc is None:
        return envelope
    return {**envelope, "operation_help": help_doc}


def dispatch_error_needs_operation_help(
    *,
    exc: BaseException | None,
    result: Any,
) -> bool:
    if isinstance(result, dict) and "error" in result:
        return True
    if isinstance(exc, TypeError) and "unexpected keyword argument" in str(exc):
        return True
    return False


def operations_args_subset_of_schema_properties(description: str, schema: dict[str, Any]) -> list[str]:
    """Return Operations arg names that are missing from schema properties (drift)."""
    props = set(((schema or {}).get("properties", {}) or {}).keys())
    missing: list[str] = []
    in_ops = False
    for raw in (description or "").splitlines():
        low = raw.strip().lower()
        if low.startswith(("operations:", "standard ops:", "ops:")):
            in_ops = True
            continue
        if not in_ops:
            continue
        if not raw.strip():
            if missing:
                break
            continue
        m = _OPS_LINE_RE.match(raw)
        if not m:
            continue
        for part in m.group(2).split(","):
            arg = part.strip().rstrip("?")
            if arg and arg != "..." and arg not in props:
                missing.append(arg)
    return missing


def measure_manifest_operation_help_inventory(
    manifest: dict[str, Any],
    overflow_metadata: dict[str, tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Inventory stub vs concrete operation projections (per tool, not per op)."""
    stub_names: list[str] = []
    concrete_names: list[str] = []
    for name, entry in manifest.items():
        template = getattr(entry, "dispatch_template", "") or ""
        is_stub = template.endswith("'{...}')") or ", ...}" in template
        if is_stub:
            stub_names.append(name)
        ops = list(getattr(entry, "ops", None) or ())
        query = f"{name} {ops[0]}" if ops else name
        sel_tool, sel_op = parse_exact_selection(
            query,
            {name},
            entry_ops={name: ops},
            overflow_metadata=overflow_metadata,
        )
        desc, schema = overflow_metadata.get(name, ("", {}))
        help_doc = (
            project_operation_help(
                sel_tool or name,
                sel_op,
                desc,
                schema,
                manifest_ops=ops,
            )
            if sel_tool
            else None
        )
        if help_doc and operation_help_has_typed_arg(help_doc):
            concrete_names.append(name)
    return {
        "total": len(manifest),
        "stub_template_count": len(stub_names),
        "concrete_help_count": len(concrete_names),
        "stub_names": sorted(stub_names),
        "concrete_names": sorted(concrete_names),
    }