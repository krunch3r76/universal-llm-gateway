"""Markdown section MCP tool: list, read, and edit sections via markdown_sections.

The markdown overflow tool and unified fs md_* ops both enter here. Lean
md_list stays opt-in; every other listing offset is coerced to an int before
descriptor paging so a digit string cannot be rejected as a lean cursor.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from markdown_sections import (
    PREAMBLE_ID,
    SectionError,
    dict_from_json,
    dict_to_markdown,
)
from markdown_sections import (
    append_section as md_append_section,
)
from markdown_sections import (
    delete_section as md_delete_section,
)
from markdown_sections import (
    insert_section as md_insert_section,
)
from markdown_sections import (
    patch_section_body as md_patch_section_body,
)
from markdown_sections import (
    read_section as md_read_section,
)
from markdown_sections import (
    replace_section as md_replace_section,
)
from mcp_events import record

from tools._document_manifest import build_document_manifest
from tools._hashing import format_sha256_uri, sha256_hex_of_bytes
from tools._lean_document_manifest import (
    contain_non_lean_offset,
    lean_encoded_offset_requires_lean,
    lean_list_sections,
    pdf_lean_not_applied,
)
from tools._lean_to_dict import (
    lean_heading_tree_dict,
    resolve_lean_list_max_depth,
    resolve_to_dict_max_depth,
)
from tools.filesystem._expected_read_sha256_boundary import (
    coerce_expected_read_sha256_at_fs_boundary,
)
from tools.filesystem._house_rules_rotation import rotate_house_rules_to_fit
from tools.filesystem._write_authority import (
    RULINGS_ARCHIVE_REL,
    HouseRulesSizeRejectedError,
    evaluate_house_rules_post_edit_size,
    is_house_rules_path,
)

from ._durable_write import (
    PreImageMismatchError,
    WriteVerifyError,
    content_sha256_hex,
    durable_rmw_text,
    lookup_write_by_idempotency_key,
    run_idempotent_write,
    write_verify_error_dict,
)
from ._file_helpers import extract_text_content, is_converted_format
from ._pdf_sections import (
    PdfSectionError,
    list_pdf_sections,
)
from ._section_mutation import (
    delete_mutation_summary,
    delete_warning,
    removed_child_headings,
    section_mutation_summary,
    shrink_warning,
)
from ._sparse_document_read import (
    param_not_applicable_error,
    resolve_document_read,
    sparse_selector_conflict_error,
)

if TYPE_CHECKING:
    from fastmcp import FastMCP

_FILES_ROOT = Path("/data/files")
_PROJECT_ROOT = Path(os.environ.get("PROJECT_ROOT", "/data/project"))


def _resolve_sandbox(sandbox: str, path: str, *, for_write: bool = False) -> Path:
    from implement_admission.closeout_helpers import cortex_files_root
    from implement_admission.scheme_resolve import resolve_fs_ingress

    root_override = _PROJECT_ROOT.resolve() if sandbox == "workspaces" else None
    try:
        ingress = resolve_fs_ingress(
            path,
            sandbox=sandbox,
            workspaces_root_override=root_override,
            cortex_root=cortex_files_root() if sandbox == "cortex" else None,
            for_write=for_write,
        )
        if ingress.resolved is not None:
            return ingress.resolved
        rel = ingress.rel_path.lstrip("/")
    except ValueError:
        # Propagate entity / top-level-creation teaching errors; do not
        # silently fall back to a bare relative under the mount.
        raise
    if sandbox == "cortex":
        root = _FILES_ROOT.resolve()
    elif sandbox == "workspaces":
        root = _PROJECT_ROOT.resolve()
    else:
        raise ValueError(
            f"Unknown sandbox {sandbox!r}. Use 'cortex' or 'workspaces' "
            "with Share URI paths (cortex:// / workspaces://)."
        )
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        record("mcp.tool.path.traversal.rejected", path=path, sandbox=sandbox)
        raise ValueError(
            f"Path {path!r} resolves outside {sandbox} root; traversal rejected"
        ) from None
    return candidate


def _read_sha256_for_file(resolved: Path) -> str:
    return sha256_hex_of_bytes(resolved.read_bytes())


def _load_text(resolved: Path) -> tuple[str | None, str | None]:
    """Load text content, using format-specific extraction for PDF/DOCX/etc."""
    try:
        if not resolved.exists():
            return None, f"File not found: {resolved.name}"
        if not resolved.is_file():
            return None, f"Not a file: {resolved.name}"
        return extract_text_content(resolved), None
    except Exception as e:
        return None, str(e)


def _retain_root_for_sandbox(sandbox: str) -> Path | None:
    if sandbox == "cortex":
        return _FILES_ROOT.resolve()
    return None


def _rmw_error_payload(
    path: str,
    resolved: Path,
    exc: PreImageMismatchError | WriteVerifyError,
) -> dict[str, Any]:
    if isinstance(exc, PreImageMismatchError):
        return {
            "error": str(exc),
            "reason": "file_sha256.mismatch",
            "path": path,
            "expected_sha256": format_sha256_uri(exc.expected_sha256),
            "actual_sha256": format_sha256_uri(exc.actual_sha256),
        }
    payload = write_verify_error_dict(exc)
    payload["path"] = path
    return payload


def _archive_path_for_rulings(sandbox: str) -> Path:
    rel = RULINGS_ARCHIVE_REL.lstrip("/")
    if sandbox == "cortex":
        return (_FILES_ROOT / rel).resolve()
    return (_PROJECT_ROOT / rel).resolve()


def _maybe_rotate_house_rules_after_image(
    *,
    path: str,
    sandbox: str,
    before_text: str,
    after_text: str,
) -> tuple[str, dict[str, Any]]:
    if not is_house_rules_path(path):
        return after_text, {}
    before_len = len(before_text.encode("utf-8"))
    decision = evaluate_house_rules_post_edit_size(
        path=path,
        post_edit_text=after_text,
        before_len=before_len,
        dest_exists=True,
    )
    if decision is None:
        return after_text, {}
    rotation = rotate_house_rules_to_fit(
        house_rules_text=after_text,
        archive_path=_archive_path_for_rulings(sandbox),
    )
    if rotation is None:
        compaction = dict(decision)
        compaction["error"] = (
            f"{decision['error']} No unretracted ruling row may be rotated out; "
            "compact or archive retracted rows explicitly, then retry."
        )
        raise HouseRulesSizeRejectedError(compaction)
    return rotation.trimmed_text, {
        "rotated_rows": rotation.rotated_rows,
        "archive_uri": rotation.archive_uri,
        "archive_written_sha256": rotation.archive_written_sha256,
    }


def _gate_house_rules_post_image(
    *, path: str, before_text: str, after_text: str
) -> None:
    """Apply the hop byte gate on the locked pre-image and post-transform body."""
    before_len = len(before_text.encode("utf-8"))
    decision = evaluate_house_rules_post_edit_size(
        path=path,
        post_edit_text=after_text,
        before_len=before_len,
        dest_exists=True,
    )
    if decision is not None:
        raise HouseRulesSizeRejectedError(decision)


def _house_rules_size_error(
    path: str, exc: HouseRulesSizeRejectedError
) -> dict[str, Any]:
    rejection = exc.rejection
    return {
        "error": rejection["error"],
        "reason": rejection["reason"],
        "path": path,
        **{k: v for k, v in rejection.items() if k not in ("error", "reason", "path")},
    }


def _durable_markdown_rmw(
    resolved: Path,
    path: str,
    sandbox: str,
    transform: Callable[[str], str],
    *,
    create_if_absent: bool = False,
) -> dict[str, Any] | None:
    """Run *transform* under ``durable_rmw_text``; return error dict or None."""
    try:
        durable_rmw_text(
            resolved,
            transform,
            retain_store_root=_retain_root_for_sandbox(sandbox),
            create_if_absent=create_if_absent,
        )
    except FileNotFoundError as exc:
        return {"error": str(exc)}
    except (PreImageMismatchError, WriteVerifyError) as exc:
        return _rmw_error_payload(path, resolved, exc)
    except OSError as exc:
        return {"error": f"Failed to write {resolved}: {exc}"}
    return None


def _classify_write_by_idempotency_key(idempotency_key: str) -> dict[str, Any]:
    """Classify a prior keyed markdown/filesystem write without reading file bytes."""
    landed = lookup_write_by_idempotency_key(idempotency_key)
    if landed is None:
        return {
            "error": f"No write is recorded for idempotency_key {idempotency_key!r}",
            "status_code": 404,
        }
    return landed


def _replay_landed_key(
    idempotency_key: str | None,
    replay_result: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any] | None:
    """Return a replay when this key already landed, before the file is touched.

    A missing row or a live owner falls through to the existing claim wait.
    """
    if not idempotency_key:
        return None
    found = lookup_write_by_idempotency_key(idempotency_key)
    if not isinstance(found, dict) or found.get("error") or found.get("reason"):
        return None
    written = found.get("written_sha256")
    if not isinstance(written, str) or len(written) != 64:
        return None
    return replay_result(
        {
            "path": found.get("path"),
            "sandbox": found.get("sandbox"),
            "written_sha256": written,
        }
    )


def _refuse_empty_write_section(section: str, op: str) -> dict[str, Any] | None:
    if not (section or "").strip():
        return {
            "error": (
                f"'section' is required for {op}: empty section targets the file "
                "preamble and is refused; use op='write' for whole-file edits."
            )
        }
    return None


def _section_write_result(
    resolved: Path,
    path: str,
    sandbox: str,
    section: str,
    signal: str,
    status: str,
    transform: Callable[[str], str | tuple[str, bool]],
    *,
    mutation_op: str | None = None,
    warn_on_shrink: bool = False,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    refused = _refuse_empty_write_section(section, mutation_op or signal)
    if refused is not None:
        return refused
    if is_converted_format(resolved):
        return {
            "error": (
                f"Cannot modify {resolved.suffix} files via section ops — "
                "converted formats are read-only (use md_list / md_read)"
            )
        }
    normalized = False
    rotation_meta: dict[str, Any] = {}

    def _apply_transform(text: str) -> str:
        nonlocal normalized
        raw = transform(text)
        if isinstance(raw, tuple):
            updated, normalized = raw
            return updated
        return raw

    def _gated_transform(text: str) -> str:
        nonlocal rotation_meta
        updated = _apply_transform(text)
        updated, rotation_meta = _maybe_rotate_house_rules_after_image(
            path=path,
            sandbox=sandbox,
            before_text=text,
            after_text=updated,
        )
        _gate_house_rules_post_image(path=path, before_text=text, after_text=updated)
        return updated

    landed = _replay_landed_key(
        idempotency_key,
        lambda replay: {
            "status": status,
            "path": path,
            "section": section,
            "written_sha256": replay["written_sha256"],
            "idempotent_replay": True,
        },
    )
    if landed is not None:
        return landed

    text, err = _load_text(resolved)
    if err:
        return {"error": err}
    try:
        preview = _apply_transform(text)
        try:
            md_read_section(text, section)
        except SectionError:
            pass
        md_read_section(preview, section)
    except SectionError as exc:
        return {"error": str(exc)}

    content_digest = content_sha256_hex(preview)

    def _perform() -> dict[str, Any]:
        try:
            rmw = durable_rmw_text(
                resolved,
                _gated_transform,
                retain_store_root=_retain_root_for_sandbox(sandbox),
            )
        except HouseRulesSizeRejectedError as exc:
            return _house_rules_size_error(path, exc)
        except FileNotFoundError as exc:
            return {"error": str(exc)}
        except SectionError as exc:
            return {"error": str(exc)}
        except (PreImageMismatchError, WriteVerifyError) as exc:
            return _rmw_error_payload(path, resolved, exc)
        except OSError as exc:
            return {"error": f"Failed to write {resolved}: {exc}"}
        try:
            prior_body = md_read_section(rmw.before_text, section)
        except SectionError:
            prior_body = ""
        try:
            new_body = md_read_section(rmw.after_text, section)
        except SectionError as exc:
            return {"error": str(exc)}
        record(signal, path=path, sandbox=sandbox, section=section)
        result: dict[str, Any] = {
            "status": status,
            "path": path,
            "section": section,
            "mutation": section_mutation_summary(prior_body, new_body),
        }
        if normalized:
            result["normalized_heading"] = True
        if warn_on_shrink and mutation_op:
            warning = shrink_warning(prior_body, new_body, op=mutation_op)
            if warning:
                result["_warning"] = warning
        if mutation_op == "md_rewrite_section":
            removed = removed_child_headings(rmw.before_text, rmw.after_text, section)
            if removed:
                result["children_removed"] = removed
                child_warning = (
                    f"{mutation_op} dropped child headings {removed}; "
                    "the stored section span includes child headings."
                )
                prior_warning = result.get("_warning")
                result["_warning"] = (
                    f"{prior_warning} {child_warning}"
                    if prior_warning
                    else child_warning
                )
        if rotation_meta:
            result.update(rotation_meta)
        result["written_sha256"] = rmw.written_sha256
        return result

    def _replay_section(replay: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": status,
            "path": path,
            "section": section,
            "written_sha256": replay["written_sha256"],
            "idempotent_replay": True,
        }

    if idempotency_key:
        return run_idempotent_write(
            idempotency_key=idempotency_key,
            sandbox=sandbox,
            rel_path=path,
            content_sha256=content_digest,
            perform=_perform,
            replay_result=_replay_section,
        )
    return _perform()


def _section_patch_result(
    resolved: Path,
    path: str,
    sandbox: str,
    section: str,
    target: str,
    content: str,
    *,
    all_occurrences: bool = False,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Patch target substring within a section — cannot truncate unmentioned body."""
    refused = _refuse_empty_write_section(section, "replace_section")
    if refused is not None:
        return refused
    if is_converted_format(resolved):
        return {
            "error": (
                f"Cannot modify {resolved.suffix} files via section ops — "
                "converted formats are read-only (use md_list / md_read)"
            )
        }
    if not target.strip():
        return {
            "error": (
                "md_replace requires target=<old substring> — it patches within "
                "the section body only. For a full section rewrite use "
                "md_rewrite_section after md_read."
            ),
            "reason": "md_replace.target_required",
        }
    landed = _replay_landed_key(
        idempotency_key,
        lambda replay: {
            "status": "replaced",
            "path": path,
            "section": section,
            "patch_mode": True,
            "written_sha256": replay["written_sha256"],
            "idempotent_replay": True,
        },
    )
    if landed is not None:
        return landed
    text, err = _load_text(resolved)
    if err:
        return {"error": err}
    try:
        md_read_section(text, section)
    except SectionError as exc:
        return {"error": str(exc)}

    rotation_meta: dict[str, Any] = {}

    def _patch_transform(locked_text: str) -> str:
        nonlocal rotation_meta
        after_text, _replacements = md_patch_section_body(
            locked_text,
            section,
            target,
            content,
            all_occurrences=all_occurrences,
        )
        after_text, rotation_meta = _maybe_rotate_house_rules_after_image(
            path=path,
            sandbox=sandbox,
            before_text=locked_text,
            after_text=after_text,
        )
        _gate_house_rules_post_image(
            path=path, before_text=locked_text, after_text=after_text
        )
        return after_text

    try:
        preview_text, _ = md_patch_section_body(
            text,
            section,
            target,
            content,
            all_occurrences=all_occurrences,
        )
    except SectionError as exc:
        return {"error": str(exc)}
    content_digest = content_sha256_hex(preview_text)

    def _perform() -> dict[str, Any]:
        try:
            rmw = durable_rmw_text(
                resolved,
                _patch_transform,
                retain_store_root=_retain_root_for_sandbox(sandbox),
            )
        except HouseRulesSizeRejectedError as exc:
            return _house_rules_size_error(path, exc)
        except FileNotFoundError as exc:
            return {"error": str(exc)}
        except SectionError as exc:
            return {"error": str(exc)}
        except (PreImageMismatchError, WriteVerifyError) as exc:
            return _rmw_error_payload(path, resolved, exc)
        except OSError as exc:
            return {"error": f"Failed to write {resolved}: {exc}"}
        try:
            prior_body = md_read_section(rmw.before_text, section)
            new_body = md_read_section(rmw.after_text, section)
            replacements_made = md_patch_section_body(
                rmw.before_text,
                section,
                target,
                content,
                all_occurrences=all_occurrences,
            )[1]
        except SectionError as exc:
            return {"error": str(exc)}
        record(
            "mcp.tool.markdown.section.patched",
            path=path,
            sandbox=sandbox,
            section=section,
        )
        result: dict[str, Any] = {
            "status": "replaced",
            "path": path,
            "section": section,
            "patch_mode": True,
            "replacements_made": replacements_made,
            "mutation": section_mutation_summary(prior_body, new_body),
        }
        if rotation_meta:
            result.update(rotation_meta)
        result["written_sha256"] = rmw.written_sha256
        return result

    def _replay_patch(replay: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "replaced",
            "path": path,
            "section": section,
            "patch_mode": True,
            "written_sha256": replay["written_sha256"],
            "idempotent_replay": True,
        }

    if idempotency_key:
        return run_idempotent_write(
            idempotency_key=idempotency_key,
            sandbox=sandbox,
            rel_path=path,
            content_sha256=content_digest,
            perform=_perform,
            replay_result=_replay_patch,
        )
    return _perform()


def _section_delete_result(
    resolved: Path,
    path: str,
    sandbox: str,
    section: str,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    refused = _refuse_empty_write_section(section, "delete_section")
    if refused is not None:
        return refused
    if section.strip() == PREAMBLE_ID:
        return {
            "error": (
                f"Refusing to delete preamble section {PREAMBLE_ID!r}; "
                "use op='write' for whole-file edits."
            )
        }
    if is_converted_format(resolved):
        return {
            "error": (
                f"Cannot modify {resolved.suffix} files via section ops — "
                "converted formats are read-only (use md_list / md_read)"
            )
        }

    def _delete_transform(text: str) -> str:
        updated = md_delete_section(text, section)
        _gate_house_rules_post_image(path=path, before_text=text, after_text=updated)
        return updated

    landed = _replay_landed_key(
        idempotency_key,
        lambda replay: {
            "status": "deleted",
            "path": path,
            "section": section,
            "written_sha256": replay["written_sha256"],
            "idempotent_replay": True,
        },
    )
    if landed is not None:
        return landed

    text, err = _load_text(resolved)
    if err:
        return {"error": err}
    try:
        preview = md_delete_section(text, section)
    except SectionError as exc:
        return {"error": str(exc)}
    content_digest = content_sha256_hex(preview)

    def _perform() -> dict[str, Any]:
        try:
            rmw = durable_rmw_text(
                resolved,
                _delete_transform,
                retain_store_root=_retain_root_for_sandbox(sandbox),
            )
        except HouseRulesSizeRejectedError as exc:
            return _house_rules_size_error(path, exc)
        except FileNotFoundError as exc:
            return {"error": str(exc)}
        except SectionError as exc:
            return {"error": str(exc)}
        except (PreImageMismatchError, WriteVerifyError) as exc:
            return _rmw_error_payload(path, resolved, exc)
        except OSError as exc:
            return {"error": f"Failed to write {resolved}: {exc}"}
        try:
            prior_body = md_read_section(rmw.before_text, section)
        except SectionError as exc:
            return {"error": str(exc)}
        record(
            "mcp.tool.markdown.section.deleted",
            path=path,
            sandbox=sandbox,
            section=section,
        )
        result: dict[str, Any] = {
            "status": "deleted",
            "path": path,
            "section": section,
            "mutation": delete_mutation_summary(prior_body),
        }
        warning = delete_warning(prior_body)
        if warning:
            result["_warning"] = warning
        result["written_sha256"] = rmw.written_sha256
        return result

    def _replay_delete(replay: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "deleted",
            "path": path,
            "section": section,
            "written_sha256": replay["written_sha256"],
            "idempotent_replay": True,
        }

    if idempotency_key:
        return run_idempotent_write(
            idempotency_key=idempotency_key,
            sandbox=sandbox,
            rel_path=path,
            content_sha256=content_digest,
            perform=_perform,
            replay_result=_replay_delete,
        )
    return _perform()


def _pdf_section_op(
    op: str,
    resolved: Path,
    path: str,
    sandbox: str,
    section: str,
    *,
    sections: list[str] | None = None,
    export: bool = False,
    chunk_cursor: int | None = None,
    expected_read_sha256: str | None = None,
    lean: bool = False,
) -> dict[str, Any]:
    """List/read PDF sections via the outline-driven (TOC) navigator."""
    if not resolved.exists():
        return {"error": f"File not found: {resolved.name}"}
    try:
        if op == "list_sections":
            listing = list_pdf_sections(resolved)
            if lean:
                return pdf_lean_not_applied(
                    path=path,
                    sandbox=sandbox,
                    listing=listing,
                )
            record(
                "mcp.tool.markdown.sections.listed",
                path=path,
                sandbox=sandbox,
                count=len(listing["sections"]),
                source=listing["source"],
            )
            return {"path": path, "sandbox": sandbox, **listing}
        if op == "to_dict":
            if expected_read_sha256:
                return param_not_applicable_error(parameter="expected_read_sha256")
            listing = list_pdf_sections(resolved)
            read_sha256 = _read_sha256_for_file(resolved)
            record(
                "mcp.tool.markdown.converted.to.dict",
                path=path,
                sandbox=sandbox,
                keys=len(listing.get("sections") or []),
                source=listing.get("source", "pdf"),
            )
            return {
                "data": {"sections": listing.get("sections") or []},
                "path": path,
                "sandbox": sandbox,
                "read_sha256": read_sha256,
                "selection": "manifest",
                "omitted": ["content"],
            }
        read_sha256 = _read_sha256_for_file(resolved)
        if export:
            text, err = _load_text(resolved)
            if err:
                return {"error": err}
            return resolve_document_read(
                path=path,
                sandbox=sandbox,
                text=text or "",
                read_sha256=read_sha256,
                export=True,
                chunk_cursor=chunk_cursor,
                chunk_cursor_provided=chunk_cursor is not None,
                expected_read_sha256=expected_read_sha256,
            )
        from ._pdf_sections import resolve_pdf_outline_read

        outlined = resolve_pdf_outline_read(
            file_path=resolved,
            path=path,
            sandbox=sandbox,
            read_sha256=read_sha256,
            section=section if section.strip() else None,
            sections=sections,
            chunk_cursor=chunk_cursor,
            chunk_cursor_provided=chunk_cursor is not None,
            expected_read_sha256=expected_read_sha256,
        )
        if outlined.get("outcome") == "ok" and outlined.get("selection") == "section":
            record(
                "mcp.tool.markdown.section.read",
                path=path,
                sandbox=sandbox,
                section=section,
                chars=len(str(outlined.get("content") or "")),
                source="pdf",
            )
        return outlined
    except PdfSectionError as e:
        return {"error": str(e)}
    except Exception as e:  # pymupdf open/parse failures surface as a tool error
        return {"error": f"PDF section extraction failed: {e}"}


def register_markdown_tools(mcp: FastMCP) -> None:
    """Attach section list, read, and write operations to one MCP server.

    Lean listing is opt-in. Non-lean string offsets are coerced here as well
    as in fs_impl, so a direct markdown call and a unified fs call agree on
    digit strings versus lean cursors.
    """

    @mcp.tool(title="Markdown Operations")
    def markdown(
        op: str,
        path: str,
        sandbox: str = "context",
        section: str = "",
        content: str = "",
        heading: str = "",
        level: int = 0,
        position: str = "",
        target: str = "",
        all_occurrences: bool = False,
        size_only: bool = False,
        lean: bool = False,
        max_depth: int | None = None,
        offset: int | str = 0,
        sections: list[str] | None = None,
        export: bool = False,
        chunk_cursor: int | None = None,
        expected_read_sha256: str | dict[str, str] = "",
        workspaces_target_repo: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Section-level markdown: list/read/replace/append/insert/delete/to_dict/from_dict.

        Operations:
          from_dict (sandbox, path, content) — whole-file create/replace from JSON heading tree
          read_section (path, sandbox?, section?, sections?, export?, chunk_cursor?, expected_read_sha256?)
          list_sections (path, sandbox?, lean?, offset?, size_only?, max_depth?)
          replace_section (path, section, target, content, sandbox?, all_occurrences?, idempotency_key?)
          rewrite_section (path, section, content, sandbox?, idempotency_key?)
          append_section (path, section, content, sandbox?, idempotency_key?)
          insert_section (path, heading, level?, position?, section?, content, sandbox?, idempotency_key?)
          delete_section (path, section, sandbox?, idempotency_key?)
          to_dict (path, sandbox?, max_depth?)

        Sandboxes: context default is rejected at runtime — use cortex or workspaces.
        cortex → /data/files with relative notes/… paths; workspaces → project root.
        Section id from md_list (``id`` rows, preamble ``__preamble__``); read ops
        with empty/omitted section return a manifest (``selection=manifest``) without
        inline body text; use ``section``, ``sections``, or ``export=true`` to expand.
        Write ops reject an empty ``section``; only ``delete_section`` refuses
        ``__preamble__``.
        from_dict: content is JSON.
        Prefer for long structured docs (cortex or workspaces sandbox, not default context).
        Use workspaces sandbox for tmp/ files (debrief log, phase docs, handoff docs).

        PDF, DOCX, ODT, EML, and HTML files are auto-converted to markdown for
        read ops (list_sections, read_section, to_dict). Write ops
        (replace/append/delete/from_dict) are text-only — converted formats
        are rejected.

        PDFs use outline-driven navigation: list_sections returns the embedded
        TOC entries (source=pdf_toc, boundary_precision=coordinate), read_section
        clips the page region between outline anchors, and to_dict nests those
        sections by heading (parent bodies under _content). PDFs with
        no outline fall back to one section per page (source=pdf_page_fallback,
        boundary_precision=page) so reads stay bounded. A PDF section read is a
        coordinate-clipped region, not an exact markdown slice.
        """
        if not op:
            return {"error": "'op' is required"}
        if op == "read_section" and idempotency_key:
            if path:
                return {
                    "error": (
                        "read_section: pass idempotency_key alone, or path with "
                        "section/sections/export, not both"
                    ),
                    "reason": "get_turn_selector_conflict",
                }
            return _classify_write_by_idempotency_key(idempotency_key)
        if not path:
            return {"error": "'path' is required"}
        try:
            _md_write_ops = frozenset(
                {
                    "replace_section",
                    "rewrite_section",
                    "append_section",
                    "insert_section",
                    "delete_section",
                }
            )
            resolved = _resolve_sandbox(sandbox, path, for_write=op in _md_write_ops)
        except ValueError as e:
            return {"error": str(e)}

        coerced_expected_read_sha256: str | None = None
        if op in ("read_section", "to_dict"):
            fs_op = "md_read" if op == "read_section" else "md_to_dict"
            digest, exp_err = coerce_expected_read_sha256_at_fs_boundary(
                op=fs_op,
                expected=expected_read_sha256,
                path=path,
                sandbox=sandbox,
                workspaces_target_repo=workspaces_target_repo,
            )
            if exp_err is not None:
                return exp_err
            coerced_expected_read_sha256 = digest or None

        if (
            op in ("list_sections", "read_section", "to_dict")
            and resolved.suffix.lower() == ".pdf"
        ):
            return _pdf_section_op(
                op,
                resolved,
                path,
                sandbox,
                section,
                sections=sections,
                export=export,
                chunk_cursor=chunk_cursor,
                expected_read_sha256=coerced_expected_read_sha256,
                lean=lean,
            )

        if op in ("list_sections", "read_section", "to_dict"):
            text, err = _load_text(resolved)
            if err:
                return {"error": err}
            read_sha256 = _read_sha256_for_file(resolved)
            if op == "list_sections":
                if lean and size_only:
                    record(
                        "mcp.tool.markdown.lean.invalid_selector_combo",
                        path=path,
                        sandbox=sandbox,
                    )
                    return sparse_selector_conflict_error(
                        "lean=true and size_only=true cannot both be set on md_list."
                    )
                if size_only:
                    record(
                        "mcp.tool.markdown.sections.listed",
                        path=path,
                        sandbox=sandbox,
                        count=0,
                        size_only=True,
                    )
                    return {
                        "path": path,
                        "sandbox": sandbox,
                        "total_chars": len(text),
                        "read_sha256": read_sha256,
                    }
                encoded_refusal = lean_encoded_offset_requires_lean(
                    offset=offset, lean=lean
                )
                if encoded_refusal is not None:
                    return encoded_refusal
                if lean:
                    return lean_list_sections(
                        path=path,
                        sandbox=sandbox,
                        text=text,
                        read_sha256=read_sha256,
                        max_depth=resolve_lean_list_max_depth(max_depth),
                        offset=offset,
                        expected_read_sha256=None,
                    )
                if isinstance(offset, str):
                    numeric_offset, offset_err = contain_non_lean_offset(offset)
                    if offset_err is not None:
                        return offset_err
                    assert numeric_offset is not None
                    offset = numeric_offset
                start = max(0, int(offset or 0))
                manifest = build_document_manifest(
                    path=path,
                    sandbox=sandbox,
                    text=text,
                    read_sha256=read_sha256,
                    descriptor_offset=start,
                )
                record(
                    "mcp.tool.markdown.sections.listed",
                    path=path,
                    sandbox=sandbox,
                    count=len(manifest.get("sections") or []),
                )
                return manifest
            if op == "read_section":
                result = resolve_document_read(
                    path=path,
                    sandbox=sandbox,
                    text=text,
                    read_sha256=read_sha256,
                    section=section if section.strip() else None,
                    sections=sections,
                    export=export,
                    chunk_cursor=chunk_cursor,
                    chunk_cursor_provided=chunk_cursor is not None,
                    expected_read_sha256=coerced_expected_read_sha256,
                )
                if "code" in result:
                    return result
                if "error" in result:
                    return result
                selection = result.get("selection")
                record(
                    "mcp.tool.markdown.section.read",
                    path=path,
                    sandbox=sandbox,
                    section=section or None,
                    chars=len(result.get("content", "")),
                    selection=selection or "section",
                )
                return result
            if export:
                return param_not_applicable_error(parameter="export")
            if sections:
                return sparse_selector_conflict_error(
                    "sections is only valid for read_section / md_read"
                )
            if coerced_expected_read_sha256:
                return param_not_applicable_error(parameter="expected_read_sha256")
            tree_depth = resolve_to_dict_max_depth(max_depth)
            built = lean_heading_tree_dict(text, max_depth=tree_depth)
            if built.get("code"):
                return built
            sparse_data = built["tree"]
            record(
                "mcp.tool.markdown.converted.to.dict",
                path=path,
                sandbox=sandbox,
                keys=len(sparse_data),
            )
            return {
                "data": sparse_data,
                "path": path,
                "sandbox": sandbox,
                "read_sha256": read_sha256,
                "selection": "manifest",
                "omitted": ["content"],
                "max_depth_applied": built["max_depth_applied"],
                "depth_rows_omitted": built["depth_rows_omitted"],
            }

        if op == "replace_section":
            return _section_patch_result(
                resolved,
                path,
                sandbox,
                section,
                target,
                content,
                all_occurrences=all_occurrences,
                idempotency_key=idempotency_key,
            )
        if op == "rewrite_section":
            return _section_write_result(
                resolved,
                path,
                sandbox,
                section,
                "mcp.tool.markdown.section.rewritten",
                "rewritten",
                lambda t: md_replace_section(t, section, content),
                mutation_op="md_rewrite_section",
                warn_on_shrink=True,
                idempotency_key=idempotency_key,
            )
        if op == "append_section":
            if not content:
                return {"error": "'content' is required for append_section"}
            return _section_write_result(
                resolved,
                path,
                sandbox,
                section,
                "mcp.tool.markdown.section.appended",
                "appended",
                lambda t: md_append_section(t, section, content),
                idempotency_key=idempotency_key,
            )
        if op == "insert_section":
            if not heading:
                return {"error": "'heading' is required for insert_section"}
            return _section_write_result(
                resolved,
                path,
                sandbox,
                section or heading,
                "mcp.tool.markdown.section.inserted",
                "inserted",
                lambda t: md_insert_section(
                    t, heading, level, position, section or None, content
                ),
                idempotency_key=idempotency_key,
            )
        if op == "delete_section":
            return _section_delete_result(
                resolved,
                path,
                sandbox,
                section,
                idempotency_key=idempotency_key,
            )
        if op == "from_dict":
            # Excluded from the house-rules size gate (ACK 658 gated md_insert
            # only). A from_dict body can exceed 8192 B on *-house-rules.md.
            if is_converted_format(resolved):
                return {
                    "error": (
                        f"Cannot write to {resolved.suffix} files — "
                        "converted formats are read-only"
                    )
                }
            if not content:
                return {"error": "'content' (JSON) is required for from_dict"}
            try:
                data = dict_from_json(content)
                md_text = dict_to_markdown(data)
            except SectionError as e:
                return {"error": str(e)}
            rmw_err = _durable_markdown_rmw(
                resolved,
                path,
                sandbox,
                lambda _: md_text,
                create_if_absent=True,
            )
            if rmw_err is not None:
                return rmw_err
            record(
                "mcp.tool.markdown.converted.from.dict",
                path=path,
                sandbox=sandbox,
                keys=len(data),
            )
            return {"status": "written", "path": path, "chars": len(md_text)}

        return {
            "error": (
                f"Unknown op: {op!r}. Use: list_sections, read_section, "
                "replace_section, rewrite_section, append_section, insert_section, "
                "delete_section, to_dict, from_dict"
            )
        }
