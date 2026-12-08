"""Shared fs op-capability table and workspaces dispatch.

Single source of truth for which ops each sandbox supports. Both the
error-message generation and the workspaces dispatch ladder derive from
OP_SANDBOXES, preventing the three-way drift documented in bus thread 1177.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

# ∀ sandbox-capability change: update only this table.
# The workspaces dispatcher and all error strings derive from it automatically.
# Shared ops (both sandboxes): read, read_multi, write, append, prepend,
#   replace, insert_at_line, list, delete, move, copy, md_* section ops.
# Substrate-specific (capability flags, not forked ladders):
#   write_binary, append_binary → cortex only.
# search → both sandboxes (conversion-aware: PDF/DOCX/ODT/EML/HTML).
# recent_commits → workspaces only (oneline subjects, no diffs).
# md_* dispatch: fs_impl markdown overflow path (not dispatch_workspaces_op).
MD_OPS: frozenset[str] = frozenset(
    {
        "md_list",
        "md_read",
        "md_to_dict",
        "md_replace",
        "md_rewrite_section",
        "md_append",
        "md_insert",
        "md_delete",
    }
)
OP_SANDBOXES: dict[str, frozenset[str]] = {
    "read": frozenset({"cortex", "workspaces"}),
    "read_multi": frozenset({"cortex", "workspaces"}),
    "write": frozenset({"cortex", "workspaces"}),
    "append": frozenset({"cortex", "workspaces"}),
    "prepend": frozenset({"cortex", "workspaces"}),
    "replace": frozenset({"cortex", "workspaces"}),
    "insert_at_line": frozenset({"cortex", "workspaces"}),
    "list": frozenset({"cortex", "workspaces"}),
    "find": frozenset({"workspaces"}),
    "recent_commits": frozenset({"workspaces"}),
    "delete": frozenset({"cortex", "workspaces"}),
    "move": frozenset({"cortex", "workspaces"}),
    "copy": frozenset({"cortex", "workspaces"}),
    "search": frozenset({"cortex", "workspaces"}),
    "write_binary": frozenset({"cortex"}),
    "append_binary": frozenset({"cortex"}),
    "resolve_sha256": frozenset({"cortex"}),
    "md_list": frozenset({"cortex", "workspaces"}),
    "md_read": frozenset({"cortex", "workspaces"}),
    "md_to_dict": frozenset({"cortex", "workspaces"}),
    "md_replace": frozenset({"cortex", "workspaces"}),
    "md_rewrite_section": frozenset({"cortex", "workspaces"}),
    "md_append": frozenset({"cortex", "workspaces"}),
    "md_insert": frozenset({"cortex", "workspaces"}),
    "md_delete": frozenset({"cortex", "workspaces"}),
}


def sandbox_op_names(sandbox: str) -> str:
    """Return a sorted, comma-separated op list for the given sandbox."""
    return ", ".join(sorted(op for op, s in OP_SANDBOXES.items() if sandbox in s))


# Per-op descriptor metadata. Keys MUST match OP_SANDBOXES exactly (enforced by test).
OP_DOC: dict[str, tuple[str, str]] = {
    "read": (
        "(path, offset?, limit?, sections?, export?, chunk_cursor?, expected_read_sha256?)",
        "read file (text or PDF/DOCX/ODT/EML/HTML); markdown/converted docs default to "
        "manifest — offset/limit windows need expected_read_sha256 from that manifest",
    ),
    "read_multi": (
        "(paths: list, sections?, export?, chunk_cursor?, expected_read_sha256?)",
        "read multiple files",
    ),
    "write": (
        "(path, content, force?, stage?, confirm?)",
        "write/create file; a shorter overwrite needs force=true or "
        "stage=true then confirm=<token> (original stays until confirm)",
    ),
    "append": ("(path, content)", "append to file"),
    "prepend": ("(path, content)", "prepend to file"),
    "replace": ("(path, target, content, all_occurrences?)", "replace text"),
    "insert_at_line": ("(path, content, line)", "insert at line number"),
    "list": ("(path?, max_depth?)", "list directory (max_depth default 3)"),
    "find": (
        "(path?, content, include_worktrees?)",
        "glob filename find (workspaces only; excludes .worktrees and "
        "ulg-arc-worktrees by default)",
    ),
    "recent_commits": (
        "(path?, since?, limit?)",
        "oneline git subjects (no diffs); sub-paths scope git log to that path",
    ),
    "delete": ("(path)", "delete file"),
    "search": (
        "(path, content, mode?, include_worktrees?)",
        "literal regex content search (case-sensitive; NOT semantic — use "
        "rag/cortex search for meaning); content holds the regex pattern; "
        "path = file or directory; cortex: mode ∈ auto|content only "
        "(filename rejected); workspaces: mode ∈ auto|content|filename "
        "(default auto reroutes bare ext-suffixed tokens to find, annotated); "
        "non-exhaustive when skipped_converted>0, skipped_oversized>0, "
        "or wall budget hit",
    ),
    "move": ("(path, target)", "rename/relocate file"),
    "copy": (
        "(path, target, target_sandbox?, expected_read_sha256?, if_absent?, expected_sha256?)",
        "copy file; dest Share URI infers sandbox even when\n"
        "                           target_sandbox is omitted; with thread= and\n"
        "                           workspaces→cortex reads the lane worktree;\n"
        "                           success includes read_sha256 after persist verify",
    ),
    "write_binary": ("(path, content)", "write base64-encoded binary"),
    "append_binary": ("(path, content)", "append base64 chunk to binary file"),
    "resolve_sha256": (
        "(content)",
        "check whether a cited sha256 digest resolves in the content store",
    ),
    "md_list": (
        "(path, offset?, size_only?, lean?, max_depth?)",
        "manifest section index (descriptor cursor via offset; lean=true for compact rows; "
        "max_depth applies only when lean=true, default levels 1–3)",
    ),
    "md_read": (
        "(path, section?, sections?, export?, chunk_cursor?, expected_read_sha256?)",
        "read manifest or expand sections (see Markdown section ops below)",
    ),
    "md_to_dict": (
        "(path, max_depth?, expected_read_sha256?)",
        "heading tree manifest without bodies (max_depth 1–6, default 6); "
        "expected_read_sha256 is param_not_applicable",
    ),
    "md_replace": (
        "(path, section, target, content, all_occurrences?)",
        "patch target substring within section body (see Markdown section ops below)",
    ),
    "md_rewrite_section": (
        "(path, section, content)",
        "replace entire section body (see Markdown section ops below)",
    ),
    "md_append": (
        "(path, section, content)",
        "append to section body (see Markdown section ops below)",
    ),
    "md_insert": (
        "(path, heading, level, position, section?, content?)",
        "insert a new section (see Markdown section ops below)",
    ),
    "md_delete": ("(path, section)", "delete section (see Markdown section ops below)"),
}


# Uniform param-contract (todo:fs-dispatch-param-contract-audit).
# Single source of truth for which of the confusable selector params each
# unified `fs` op actually consumes, and which it requires. Enforced once at
# the `_fs_impl` chokepoint so all three dispatch paths (md_* tool, cortex
# `files`, workspaces) share one contract instead of per-dispatcher ad-hoc
# guards. Generalizes the assertion-21250 fix (md_* + target / empty section).
#
# Only the confusable subset is policed — params that are broadly applicable
# (path, content) or inert (offset, limit, binary, max_depth, include_untracked,
# description, paths, thread) are never rejected.
CONTRACT_PARAMS: tuple[str, ...] = (
    "target",
    "section",
    "sections",
    "export",
    "chunk_cursor",
    "expected_read_sha256",
    "line",
    "heading",
    "level",
    "position",
    "all_occurrences",
    "mode",
    "include_worktrees",
    "size_only",
    "lean",
    "force",
    "stage",
    "confirm",
)

# Accepted values for the search `mode` selector (empty string == "auto").
SEARCH_MODES: frozenset[str] = frozenset({"auto", "content", "filename"})

PARAM_PURPOSE: dict[str, str] = {
    "target": "text anchor for replace / destination for move·copy",
    "section": "named ATX section for the markdown (md_*) ops",
    "line": "1-indexed insertion point for insert_at_line",
    "heading": "new section heading for md_insert",
    "level": "new section depth for md_insert",
    "position": "placement (end|after|before) for md_insert",
    "all_occurrences": "replace-all flag for replace",
    "mode": "search routing selector (auto|content|filename) for search",
    "include_worktrees": (
        "when true, fs find and search include .worktrees and ulg-arc-worktrees paths"
    ),
    "size_only": "size-only list_sections flag for md_list",
    "lean": "compact md_list rows (id, level, char_count) — opt-in; conflicts with size_only",
    "offset": "descriptor cursor for md_list pagination (not line offset)",
    "sections": "batched section ids for document read expansion",
    "export": (
        "sanctioned override: explicit whole-document export in bounded chunks; "
        "continue with chunk_cursor"
    ),
    "chunk_cursor": (
        "code-point cursor for chunked export or single-section chunk path "
        "(read, md_read, markdown read_section)"
    ),
    "expected_read_sha256": (
        "full-file hash precondition; required to open an offset/limit window on "
        "markdown/converted documents (proof of prior md_list)"
    ),
    "force": "admit an in-place shorter overwrite and return force_ack",
    "stage": "write a temp body and leave the original untouched",
    "confirm": "replace the original with the staged body for this token",
}

# unified op -> confusable params it actually consumes
OP_CONSUMES: dict[str, frozenset[str]] = {
    "read": frozenset(
        {"section", "sections", "export", "chunk_cursor", "expected_read_sha256"}
    ),
    "read_multi": frozenset(
        {"section", "sections", "export", "chunk_cursor", "expected_read_sha256"}
    ),
    "write": frozenset({"force", "stage", "confirm"}),
    "write_binary": frozenset(),
    "append_binary": frozenset(),
    "resolve_sha256": frozenset(),
    "append": frozenset(),
    "prepend": frozenset(),
    "replace": frozenset({"target", "all_occurrences"}),
    "insert_at_line": frozenset({"line"}),
    "list": frozenset(),
    "find": frozenset({"include_worktrees"}),
    "recent_commits": frozenset(),
    "search": frozenset({"mode", "include_worktrees"}),
    "move": frozenset({"target"}),
    "copy": frozenset({"target", "expected_read_sha256"}),
    "delete": frozenset(),
    "md_list": frozenset({"size_only", "offset", "lean"}),
    "md_read": frozenset(
        {"section", "sections", "export", "chunk_cursor", "expected_read_sha256"}
    ),
    "md_to_dict": frozenset({"expected_read_sha256"}),
    "md_replace": frozenset({"section", "target", "all_occurrences"}),
    "md_rewrite_section": frozenset({"section"}),
    "md_append": frozenset({"section"}),
    "md_delete": frozenset({"section"}),
    "md_insert": frozenset({"heading", "level", "position", "section"}),
}

SINGLE_PATH_EXPECTED_READ_OPS = frozenset(
    op
    for op, consumes in OP_CONSUMES.items()
    if "expected_read_sha256" in consumes and op != "read_multi"
)

# unified op -> selectors that MUST be non-default (else a destructive default
# target is hit silently): replace/move/copy → target, insert_at_line → line,
# md_replace/md_append/md_delete → section (empty section == file preamble).
OP_REQUIRES: dict[str, frozenset[str]] = {
    "replace": frozenset({"target"}),
    "insert_at_line": frozenset({"line"}),
    "move": frozenset({"target"}),
    "copy": frozenset({"target"}),
    "md_replace": frozenset({"section", "target"}),
    "md_rewrite_section": frozenset({"section"}),
    "md_append": frozenset({"section"}),
    "md_delete": frozenset({"section"}),
}

# Tailored guidance for the destructive-default required-selector violations.
REQUIRED_HINTS: dict[tuple[str, str], str] = {
    ("replace", "target"): (
        "an empty target would have no anchor to find. Pass target=<old text>."
    ),
    ("insert_at_line", "line"): (
        "line defaults to 0; pass a 1-indexed line number for the insertion point."
    ),
    ("move", "target"): (
        "an empty target resolves to the sandbox root and would relocate the "
        "file there silently. Pass target=<destination path>."
    ),
    ("copy", "target"): (
        "an empty target resolves to the sandbox root and would copy the file "
        "there silently. Pass target=<destination path>."
    ),
    ("md_replace", "target"): (
        "md_replace patches within a section only — pass target=<old substring> "
        "from md_read. For a full section rewrite use md_rewrite_section."
    ),
    ("md_replace", "section"): (
        "an empty section targets the file preamble (YAML frontmatter / "
        "pre-heading body) and would silently overwrite it. Pass "
        "section=<id> (from md_list), or use op='write' for the whole file."
    ),
    ("md_append", "section"): (
        "an empty section targets the file preamble (YAML frontmatter / "
        "pre-heading body) and would silently append into it. Pass "
        "section=<id> (from md_list)."
    ),
    ("md_delete", "section"): (
        "an empty section targets the file preamble (YAML frontmatter / "
        "pre-heading body) and would silently delete it. Pass "
        "section=<id> (from md_list); __preamble__ is refused."
    ),
}


def _param_provided(name: str, value: Any) -> bool:
    """True when a contract param carries a non-default (caller-supplied) value."""
    if name in ("line", "level"):
        return bool(value)  # int sentinel is 0
    if name == "chunk_cursor":
        return value is not None and value != ""
    if name in (
        "all_occurrences",
        "include_worktrees",
        "size_only",
        "lean",
        "export",
        "force",
        "stage",
    ):
        return value is True
    if name == "confirm":
        return bool(str(value or "").strip())
    if name == "sections":
        return bool(value)
    if name == "expected_read_sha256":
        if value is None:
            return False
        if isinstance(value, dict):
            return True
        return bool(str(value).strip())
    if name == "section":
        return bool(str(value).strip())
    return bool(value)


def _ops_consuming(param: str) -> str:
    return (
        ", ".join(sorted(op for op, c in OP_CONSUMES.items() if param in c)) or "(none)"
    )


def validate_op_params(op: str, values: dict[str, Any]) -> dict[str, str] | None:
    """Enforce the uniform (op -> consumed/required param) contract.

    Returns a self-describing ``{"error": ...}`` dict on the first violation, or
    ``None`` when *op* is unknown (left to the dispatcher) or fully compliant.
    Required-selector checks run first so a destructive-default omission is
    reported before an unrelated stray param.
    """
    consumes = OP_CONSUMES.get(op)
    if consumes is None:
        return None
    for param in OP_REQUIRES.get(op, frozenset()):
        if not _param_provided(param, values.get(param)):
            hint = REQUIRED_HINTS.get((op, param), f"{param!r} is required for {op}.")
            return {"error": f"'{param}' is required for {op}: {hint}"}
    for param in CONTRACT_PARAMS:
        if param in consumes:
            continue
        if _param_provided(param, values.get(param)):
            return {
                "error": (
                    f"'{param}' ({PARAM_PURPOSE[param]}) is not used by op={op!r} "
                    f"and would be silently ignored. It applies to: "
                    f"{_ops_consuming(param)}."
                )
            }
    return None


def _sandbox_only_note(sandboxes: frozenset[str]) -> str:
    if sandboxes == frozenset({"workspaces"}):
        return " (workspaces sandbox only)"
    if sandboxes == frozenset({"cortex"}):
        return " (cortex sandbox only)"
    return ""


def sandbox_op_doc() -> str:
    """Build the fs tool docstring 'Standard ops' section from OP_SANDBOXES.

    Markdown section ops are documented separately by ``md_section_op_doc()`` so
    each md op appears exactly once in the combined fs descriptor.
    """
    lines = ["        Standard ops:"]
    for op in sorted(op for op in OP_SANDBOXES if op not in MD_OPS):
        params, desc = OP_DOC[op]
        note = _sandbox_only_note(OP_SANDBOXES[op])
        if "\n" in desc:
            first, rest = desc.split("\n", 1)
            lines.append(f"          {op:<14} {params:<36} — {first}")
            lines.append(f"          {'':14} {'':36}   {rest}{note}")
        else:
            lines.append(f"          {op:<14} {params:<36} — {desc}{note}")
    return "\n".join(lines)


def md_section_op_doc() -> str:
    """Build the fs tool docstring 'Markdown section ops' section."""
    return (
        "Markdown section ops (for large docs):\n"
        "  md_list    (path, offset?, size_only?, lean?, max_depth?) — manifest section index "
        "(lean=true: compact rows, max_depth=heading-level cutoff default 3; PDFs: embedded outline; "
        "markdown: ATX headings plus line-anchored XML blocks such as `<scope>` / `<task_guidance>` "
        "on six-block handoff packets; offset pages descriptors)\n"
        "  md_read    (path, section?, sections?, export?, expected_read_sha256?) — default manifest; section/sections/export expand. XML block keys: `<tag>` or bare `tag`\n"
        "  md_to_dict (path, max_depth?, expected_read_sha256?) — heading tree manifest "
        "without bodies (max_depth default 6); expected_read_sha256 is param_not_applicable\n"
        "  md_replace (path, section, target, content, all_occurrences?)  — patch target substring within the section body only; target required; cannot truncate unmentioned content; the section span includes child headings\n"
        "  md_rewrite_section (path, section, content)  — replace the entire section body (explicit rewrite after md_read); response includes mutation and _warning when body shrinks by >50% or children_removed when the rewrite drops nested headings; the section span includes child headings\n"
        "  md_append  (path, section, content)  — append to section body (text files only); same heading-less-content contract as md_replace\n"
        "  md_insert  (path, heading, level, position, section?, content?) — insert a new section (text files only); position: end|after|before; section is anchor for after/before; same heading-less-content contract as md_replace\n"
        "  md_delete  (path, section)           — delete section (text files only); response includes mutation summary of removed body; the section span includes child headings\n"
        "md_replace/md_rewrite_section/md_delete REQUIRE a non-empty section — "
        "md_replace patches via target= within the section; md_rewrite_section "
        "replaces the entire named-section body; an empty section means the file preamble "
        "(YAML frontmatter / pre-heading body), so omitting it is rejected (422) to "
        "prevent silent preamble clobbering.\n"
        "Converted formats such as PDF are read-only for markdown section ops:\n"
        "use ``md_list`` / ``md_read`` to inspect them, not ``md_replace`` /\n"
        "``md_append`` / ``md_insert`` / ``md_delete``."
    )


def advertised_standard_ops() -> frozenset[str]:
    """Ops in the fs tool Standard ops section — derived from OP_SANDBOXES."""
    return frozenset(OP_SANDBOXES)


def unknown_op_error(op: str, sandbox: str) -> dict[str, str]:
    """Return a standard 'unknown op' error dict, derived from OP_SANDBOXES."""
    if op not in OP_SANDBOXES:
        return {"error": f"Unknown op: {op!r}. Available: {sandbox_op_names(sandbox)}"}
    return {
        "error": (
            f"Unknown {sandbox} op: {op!r}. Available: {sandbox_op_names(sandbox)}"
        )
    }


def dispatch_workspaces_op(
    op: str,
    path: str,
    paths: list[str] | None,
    content: str,
    target: str,
    line: int,
    all_occurrences: bool,
    include_untracked: bool,
    binary: bool,
    max_depth: int,
    offset: int,
    limit: int,
    overflow_registry: dict[str, Callable[..., Any]],
    workflow_hints: dict[str, Any],
    mode: str = "",
    since: str = "",
    include_worktrees: bool = False,
    *,
    section: str = "",
    sections: list[str] | None = None,
    export: bool = False,
    chunk_cursor: int | None = None,
    expected_read_sha256: str = "",
    workspaces_target_repo: str | None = None,
    force: bool = False,
    stage: bool = False,
    confirm: str = "",
) -> dict[str, Any]:
    """Dispatch a workspaces-sandbox fs op via the project adapter.

    ∀ op ∈ OP_SANDBOXES ∧ "workspaces" ∈ OP_SANDBOXES[op]: handled here.
    ∀ op ∉ OP_SANDBOXES ∨ "workspaces" ∉ OP_SANDBOXES[op]: returns error dict.

    read_multi is implemented as map-over-read using the same
    {path: result_or_error} shape as the cortex read_files_batch_impl.
    """
    if op not in OP_SANDBOXES or "workspaces" not in OP_SANDBOXES[op]:
        return unknown_op_error(op, "workspaces")

    bound_expected = expected_read_sha256
    if op in SINGLE_PATH_EXPECTED_READ_OPS and path:
        from tools.filesystem._expected_read_sha256_boundary import (
            coerce_expected_read_sha256_at_fs_boundary,
        )

        bound_expected, exp_err = coerce_expected_read_sha256_at_fs_boundary(
            op=op,
            expected=expected_read_sha256,
            path=path,
            sandbox="workspaces",
            workspaces_target_repo=workspaces_target_repo,
        )
        if exp_err is not None:
            return exp_err

    if op == "read":
        fn = overflow_registry.get("read_project_file")
        if fn is None:
            return {"error": "read_project_file tool not available"}
        return fn(
            path,
            binary=binary,
            offset=offset,
            limit=limit,
            section=section or None,
            sections=sections,
            export=export,
            chunk_cursor=chunk_cursor,
            expected_read_sha256=bound_expected,
        )

    if op == "read_multi":
        if not paths:
            return {"error": "'paths' is required for read_multi"}
        fn = overflow_registry.get("read_project_multi")
        if fn is None:
            return {"error": "read_project_multi tool not available"}
        try:
            return fn(
                paths,
                binary=binary,
                offset=offset,
                limit=limit,
                section=section or None,
                sections=sections,
                export=export,
                chunk_cursor=chunk_cursor,
                expected_read_sha256=expected_read_sha256 or None,
            )
        except Exception as exc:
            return {"error": str(exc)}

    if op == "write":
        fn = overflow_registry.get("write_project_file")
        if fn is None:
            return {"error": "write_project_file tool not available"}
        return fn(path, content, force=force, stage=stage, confirm=confirm)

    if op == "list":
        fn = overflow_registry.get("list_project_files")
        if fn is None:
            return {"error": "list_project_files tool not available"}
        return fn(path, include_untracked=include_untracked, max_depth=max_depth)

    if op == "recent_commits":
        from tools.filesystem._recent_commits import recent_commits_impl

        return recent_commits_impl(path=path, since=since, limit=limit)

    if op == "find":
        if not content:
            return {
                "error": (
                    "'content' is required for find and holds the filename or "
                    "glob pattern. Example: fs(op='find', sandbox='workspaces', "
                    "path='universal-llm-gateway', content='session_handoff.py')"
                )
            }
        from tools.filesystem._search_helpers import find_workspaces_files

        try:
            return find_workspaces_files(
                pattern=content,
                directory=path,
                include_worktrees=include_worktrees,
            )
        except ValueError as exc:
            return {"error": str(exc)}

    if op == "search":
        if not content:
            return {
                "error": (
                    "'content' is required for search and holds the "
                    "regex query string. Example: fs(op='search', "
                    "sandbox='workspaces', "
                    "path='universal-llm-gateway', "
                    "content='Error occurred')"
                )
            }
        fn = overflow_registry.get("search_project_files")
        if fn is None:
            return {"error": "search_project_files tool not available"}
        search_kwargs: dict[str, Any] = {
            "directory": path,
            "include_untracked": include_untracked,
            "mode": mode or "auto",
            "include_worktrees": include_worktrees,
        }
        if limit > 0:
            search_kwargs["max_results"] = limit
        return fn(content, **search_kwargs)

    if op in {"append", "prepend"}:
        fn = overflow_registry.get("edit_project_file")
        if fn is None:
            return {"error": "edit_project_file tool not available"}
        return fn(path, op, content)

    if op == "replace":
        fn = overflow_registry.get("edit_project_file")
        if fn is None:
            return {"error": "edit_project_file tool not available"}
        return fn(
            path,
            "replace",
            content,
            target_str=target,
            all_occurrences=all_occurrences,
        )

    if op == "insert_at_line":
        fn = overflow_registry.get("edit_project_file")
        if fn is None:
            return {"error": "edit_project_file tool not available"}
        return fn(path, "insert_at_line", content, line=line)

    if op == "move":
        fn = overflow_registry.get("move_project_file")
        if fn is None:
            return {"error": "move_project_file tool not available"}
        return fn(path, target)

    if op == "copy":
        fn = overflow_registry.get("copy_project_file")
        if fn is None:
            return {"error": "copy_project_file tool not available"}
        return fn(path, target)

    if op == "delete":
        if not path:
            return {"error": "'path' is required for delete"}
        fn = overflow_registry.get("delete_project_file")
        if fn is None:
            return {"error": "delete_project_file tool not available"}
        result = fn(path)
        if "error" not in result:
            result["_next"] = workflow_hints["delete_workspaces"]
        return result

    return unknown_op_error(op, "workspaces")  # pragma: no cover
