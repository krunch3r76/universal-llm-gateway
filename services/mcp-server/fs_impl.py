"""Unified ``fs`` implementation — single surface-aware chokepoint.

``fs`` and ``fs_read`` both enter here. Lean ``md_list`` may carry a string
cursor; every other op has its offset coerced to int before dispatch so a
digit string cannot reach line slicing.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from endpoint_surface import Surface
from fs_roots import (
    bind_workspaces_root,
    life_workspaces_resolution_fields,
    permission_refusal,
)
from project_ops import workspaces_impl_registry
from tool_error_enricher import fs_missing_sandbox_hint
from tools._durable_write import WriteVerifyError, write_verify_error_dict
from tools._lean_document_manifest import contain_non_lean_offset
from tools.filesystem._batch_ingress import (
    apply_lane_ingress,
    attach_batch_key_remap,
    prepare_fs_call_ingress,
    resolve_copy_target_ingress,
)
from tools.filesystem._cross_sandbox import copy_between_sandboxes_impl
from tools.filesystem._fs_dispatch import (
    SEARCH_MODES,
    dispatch_workspaces_op,
    validate_op_params,
)
from tools.filesystem._ops_paths import CopyRefusalError
from tools.filesystem._paths import FS_WORKFLOW_HINTS

if TYPE_CHECKING:
    from collections.abc import Callable

_VALID_ROOTS = frozenset({"cortex", "workspaces"})
_SANDBOX_TOOL: dict[str, str] = {"cortex": "files"}
_MD_OP_MAP: dict[str, str] = {
    "md_list": "list_sections",
    "md_read": "read_section",
    "md_to_dict": "to_dict",
    "md_replace": "replace_section",
    "md_rewrite_section": "rewrite_section",
    "md_append": "append_section",
    "md_insert": "insert_section",
    "md_delete": "delete_section",
}
_PATH_WRITE_OPS = frozenset(
    {
        "write",
        "append",
        "prepend",
        "replace",
        "insert_at_line",
        "write_binary",
        "append_binary",
        "delete",
        "md_replace",
        "md_rewrite_section",
        "md_append",
        "md_insert",
        "md_delete",
    }
)


def _lane_provenance_fields(*, thread: str, branch: str, root: Path) -> dict[str, str]:
    return {
        "lane_thread": thread,
        "lane_branch": branch,
        "lane_worktree_root": str(root.resolve()),
    }


def _resolve_workspaces_binding(
    *,
    surface: Surface,
    thread: str | None,
) -> tuple[Any, dict[str, str] | None, dict[str, str] | None]:
    """Return (context_manager, lane_fields, error_dict)."""
    if not thread or not str(thread).strip():
        return bind_workspaces_root(surface), None, None
    from lane_branch_root import (
        LaneBranchResolutionError,
        bind_lane_worktree_root,
        branch_for_thread,
        root_for_thread,
    )

    thread_id = str(thread).strip()
    try:
        branch = branch_for_thread(thread_id)
        root = root_for_thread(thread_id)
    except LaneBranchResolutionError as exc:
        return None, None, {"error": str(exc)}
    return (
        bind_lane_worktree_root(root),
        _lane_provenance_fields(thread=thread_id, branch=branch, root=root),
        None,
    )


def fs_impl(
    *,
    surface: Surface,
    overflow_registry: dict[str, Callable[..., Any]],
    op: str,
    sandbox: str,
    path: str,
    paths: list[str] | None,
    content: str,
    target: str,
    target_sandbox: str,
    line: int,
    section: str,
    all_occurrences: bool,
    include_untracked: bool,
    binary: bool,
    max_depth: int,
    offset: int | str,
    limit: int,
    expected_sha256: str,
    if_absent: bool,
    heading: str = "",
    level: int = 0,
    position: str = "",
    mode: str = "",
    thread: str | None = None,
    since: str = "",
    include_worktrees: bool = False,
    size_only: bool = False,
    lean: bool = False,
    sections: list[str] | None = None,
    export: bool = False,
    expected_read_sha256: str | dict[str, str] = "",
    chunk_cursor: int | None = None,
    force: bool = False,
    stage: bool = False,
    confirm: str = "",
) -> dict[str, Any]:
    """Dispatch one sandboxed fs op after offset containment.

    Lean ``md_list`` keeps ``offset`` as ``int | str`` so a ``d{depth}:{row}``
    cursor still pages. Every other op coerces a digit string to ``int`` and
    refuses other strings with an error envelope, before workspaces or cortex
    reads slice lines. Returns the op payload or an error dict; no write.
    """
    if not op:
        return {"error": "'op' is required"}
    if not (op == "md_list" and lean):
        numeric_offset, offset_err = contain_non_lean_offset(offset)
        if offset_err is not None:
            return offset_err
        assert numeric_offset is not None
        offset = numeric_offset
    if mode and mode not in SEARCH_MODES:
        return {
            "error": (
                f"Invalid mode: {mode!r}. Accepted values: auto (default — "
                "heuristic routing), content (force content regex search), "
                "filename (glob filename find, workspaces only)."
            )
        }

    call = prepare_fs_call_ingress(
        surface=surface,
        sandbox=sandbox,
        path=path,
        paths=paths,
        for_write=op in _PATH_WRITE_OPS,
        resolve_batch=op == "read_multi",
    )
    if call.error is not None:
        return {"error": call.error}
    ingress_meta = call.meta
    effective_sandbox = call.sandbox
    effective_path = call.path
    effective_paths = call.paths
    batch_originals = call.batch_originals
    lane_thread = str(thread).strip() if thread else ""
    workspaces_target_repo: str | None = None
    if lane_thread and effective_sandbox == "workspaces":
        from lane_branch_root import GATEWAY_REPO_DIRNAME

        workspaces_target_repo = GATEWAY_REPO_DIRNAME

    if effective_sandbox not in _VALID_ROOTS:
        return {"error": fs_missing_sandbox_hint(path, surface=surface)}
    if target_sandbox and target_sandbox not in _VALID_ROOTS:
        return {
            "error": (
                "target_sandbox must be 'cortex' or 'workspaces', "
                f"got {target_sandbox!r}"
            )
        }

    copy_dest_sandbox = target_sandbox
    if op in {"copy", "move"} and target.strip():
        try:
            dest_ingress = resolve_copy_target_ingress(
                target,
                target_sandbox=target_sandbox,
                source_sandbox=effective_sandbox,
                surface=surface,
            )
        except ValueError as exc:
            return {"error": str(exc)}
        copy_dest_sandbox = dest_ingress.sandbox
        target = dest_ingress.rel_path

    refusal = permission_refusal(
        surface,
        effective_sandbox,
        op,
        target_sandbox=copy_dest_sandbox,
    )
    if refusal is not None:
        return refusal

    if (
        lane_thread
        and op in {"copy", "move"}
        and copy_dest_sandbox
        and copy_dest_sandbox != effective_sandbox
    ):
        if op == "move":
            return {
                "error": (
                    "thread= is not supported for cross-sandbox move; "
                    "would delete lane source"
                )
            }
        if effective_sandbox == "cortex" and copy_dest_sandbox == "workspaces":
            return {
                "error": (
                    "thread= is not supported for cortex→workspaces cross-sandbox copy"
                )
            }

    contract_error = validate_op_params(
        op,
        {
            "target": target,
            "section": section,
            "line": line,
            "heading": heading,
            "level": level,
            "position": position,
            "all_occurrences": all_occurrences,
            "mode": mode,
            "include_worktrees": include_worktrees,
            "size_only": size_only,
            "lean": lean,
            "sections": sections,
            "export": export,
            "chunk_cursor": chunk_cursor,
            "expected_read_sha256": expected_read_sha256,
            "force": force,
            "stage": stage,
            "confirm": confirm,
        },
    )
    if contract_error is not None:
        return contract_error

    if op.startswith("md_"):
        md_fn = overflow_registry.get("markdown")
        if md_fn is None:
            return {"error": "markdown tool not available"}
        md_op = _MD_OP_MAP.get(op)
        if md_op is None:
            valid = ", ".join(sorted(_MD_OP_MAP))
            return {"error": f"Unknown markdown op: {op!r}. Available: {valid}"}
        if effective_sandbox == "workspaces":
            bind_ctx, lane_fields, bind_error = _resolve_workspaces_binding(
                surface=surface,
                thread=thread,
            )
            if bind_error is not None:
                return bind_error
            with bind_ctx as root:
                if lane_thread and path.strip():
                    effective_path, lane_ingress_meta = apply_lane_ingress(
                        path=path,
                        sandbox=effective_sandbox,
                        for_write=op in _PATH_WRITE_OPS,
                        lane_root=root,
                    )
                    ingress_meta.update(lane_ingress_meta)
                result = md_fn(
                    op=md_op,
                    path=effective_path,
                    sandbox=effective_sandbox,
                    section=section,
                    content=content,
                    heading=heading,
                    level=level,
                    position=position,
                    target=target,
                    all_occurrences=all_occurrences,
                    size_only=size_only,
                    lean=lean,
                    max_depth=max_depth,
                    offset=offset,
                    sections=sections,
                    export=export,
                    chunk_cursor=chunk_cursor,
                    expected_read_sha256=expected_read_sha256,
                    workspaces_target_repo=workspaces_target_repo,
                )
            if isinstance(result, dict) and "error" not in result:
                result.update(ingress_meta)
                result.update(
                    life_workspaces_resolution_fields(
                        surface, root, rel_path=effective_path
                    )
                )
                if lane_fields:
                    result.update(lane_fields)
            return result
        result = md_fn(
            op=md_op,
            path=effective_path,
            sandbox=effective_sandbox,
            section=section,
            content=content,
            heading=heading,
            level=level,
            position=position,
            target=target,
            all_occurrences=all_occurrences,
            size_only=size_only,
            lean=lean,
            max_depth=max_depth,
            offset=offset,
            sections=sections,
            export=export,
            chunk_cursor=chunk_cursor,
            expected_read_sha256=expected_read_sha256,
            workspaces_target_repo=workspaces_target_repo,
        )
        if isinstance(result, dict) and "error" not in result:
            result.update(ingress_meta)
        return result

    if op == "copy" and copy_dest_sandbox and copy_dest_sandbox != effective_sandbox:
        if not effective_path:
            return {"error": "'path' is required for copy"}
        if not target:
            return {"error": "'target' is required for copy"}
        bound_expected_read: str | None = None
        if expected_read_sha256:
            from tools.filesystem._expected_read_sha256_boundary import (
                coerce_expected_read_sha256_at_fs_boundary,
            )

            bound_expected_read, pin_err = coerce_expected_read_sha256_at_fs_boundary(
                op="copy",
                expected=expected_read_sha256,
                path=effective_path,
                sandbox=effective_sandbox,
            )
            if pin_err is not None:
                return pin_err
        lane_root: Path | None = None
        lane_fields: dict[str, str] | None = None
        copy_source = effective_path
        if lane_thread and effective_sandbox == "workspaces":
            from lane_branch_root import (
                LaneBranchResolutionError,
                branch_for_thread,
                root_for_thread,
            )

            try:
                branch = branch_for_thread(lane_thread)
                lane_root = root_for_thread(lane_thread)
            except LaneBranchResolutionError as exc:
                return {"error": str(exc)}
            lane_fields = _lane_provenance_fields(
                thread=lane_thread, branch=branch, root=lane_root
            )
            copy_source, lane_ingress_meta = apply_lane_ingress(
                path=effective_path,
                sandbox=effective_sandbox,
                for_write=False,
                lane_root=lane_root,
            )
            ingress_meta.update(lane_ingress_meta)
        try:
            result = copy_between_sandboxes_impl(
                effective_sandbox,
                copy_source,
                copy_dest_sandbox,
                target,
                surface=surface,
                source_root=lane_root,
                expected_read_sha256=bound_expected_read,
                if_absent=if_absent,
                expected_sha256=expected_sha256 or None,
                lane_fields=lane_fields,
            )
        except WriteVerifyError as exc:
            return write_verify_error_dict(exc)
        except (ValueError, FileNotFoundError, OSError) as exc:
            return {"error": str(exc)}
        if "error" in result:
            return result
        result["_next"] = FS_WORKFLOW_HINTS["copy"]
        result.update(ingress_meta)
        return result

    if effective_sandbox == "workspaces":
        impl_registry = {
            **workspaces_impl_registry(),
            **overflow_registry,
        }
        bind_ctx, lane_fields, bind_error = _resolve_workspaces_binding(
            surface=surface,
            thread=thread,
        )
        if bind_error is not None:
            return bind_error
        with bind_ctx as root:
            if lane_thread and path.strip():
                effective_path, lane_ingress_meta = apply_lane_ingress(
                    path=path,
                    sandbox=effective_sandbox,
                    for_write=op in _PATH_WRITE_OPS,
                    lane_root=root,
                )
                ingress_meta.update(lane_ingress_meta)
            result = dispatch_workspaces_op(
                op,
                effective_path,
                effective_paths,
                content,
                target,
                line,
                all_occurrences,
                include_untracked,
                binary,
                max_depth,
                offset,
                limit,
                impl_registry,
                FS_WORKFLOW_HINTS,
                mode=mode,
                since=since,
                include_worktrees=include_worktrees,
                section=section,
                sections=sections,
                export=export,
                chunk_cursor=chunk_cursor,
                expected_read_sha256=expected_read_sha256,
                workspaces_target_repo=workspaces_target_repo,
                force=force,
                stage=stage,
                confirm=confirm,
            )
        if isinstance(result, dict) and "error" not in result:
            attach_batch_key_remap(
                result,
                batch_originals=batch_originals,
                resolved_paths=effective_paths,
            )
            result.update(ingress_meta)
            result.update(
                life_workspaces_resolution_fields(
                    surface, root, rel_path=effective_path
                )
            )
            if lane_fields:
                result.update(lane_fields)
        return result

    tool_name = _SANDBOX_TOOL[effective_sandbox]
    fn = overflow_registry.get(tool_name)
    if fn is None:
        return {"error": f"{tool_name} tool not available"}
    try:
        result = fn(
            op=op,
            path=effective_path,
            paths=effective_paths or [],
            content=content,
            target=target,
            line=line,
            all_occurrences=all_occurrences,
            binary=binary,
            offset=offset,
            limit=limit,
            expected_sha256=expected_sha256,
            if_absent=if_absent,
            mode=mode,
            section=section,
            sections=sections,
            export=export,
            chunk_cursor=chunk_cursor,
            expected_read_sha256=expected_read_sha256,
            force=force,
            stage=stage,
            confirm=confirm,
        )
        if isinstance(result, dict) and "error" not in result:
            attach_batch_key_remap(
                result,
                batch_originals=batch_originals,
                resolved_paths=effective_paths,
            )
            result.update(ingress_meta)
        return result
    except WriteVerifyError as exc:
        return write_verify_error_dict(exc)
    except CopyRefusalError as exc:
        return exc.payload
    except (ValueError, FileNotFoundError) as exc:
        return {"error": str(exc)}
