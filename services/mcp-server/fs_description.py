"""Build the ``fs`` MCP tool description from PERMISSIONS-derived blurbs."""

from __future__ import annotations

from endpoint_surface import Surface
from fs_roots import derive_fs_sandbox_intro
from tools.filesystem._fs_dispatch import md_section_op_doc, sandbox_op_doc


def build_fs_tool_description(surface: Surface) -> str:
    """Compact tools/list description: calling contract + ops inventory + skill depth.

    Long narrative (PDF extraction, hash provenance, consult-class, oversized
    manifests) lives in MCP-served ``agent_skill:fs`` on ``/mcp/code``.
    """
    sandbox_intro, find_blurb, search_blurb = derive_fs_sandbox_intro(surface)
    return (
        f"{sandbox_intro}"
        "Sandboxed file I/O (`op` required; sandbox or Share URI). "
        "Ops vocabulary is the Standard ops + Markdown section ops inventory "
        "below. Prefer `md_list` / section `md_read` for large docs.\n\n"
        "Errors/gates callers must handle: unknown op; "
        "`window_gated: true` without `expected_read_sha256` on document windows; "
        "consult-class refuse after the first write; "
        "`thread=` with `sandbox=workspaces` refuses when the lane has no branch "
        "association; CAS mismatch on `expected_sha256`.\n\n"
        f"{find_blurb}"
        f"{search_blurb}"
        f"{sandbox_op_doc()}\n\n"
        f"{md_section_op_doc()}\n\n"
        "Depth: `agent_skill:fs`."
    )
