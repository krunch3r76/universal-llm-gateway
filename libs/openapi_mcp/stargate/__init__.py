"""Stargate capabilities router OpenAPI → MCP adapter (pipeline facade)."""

from openapi_mcp.stargate.codegen import (
    check_generated_module,
    check_generated_module_detailed,
    dry_run_generate,
    generate_adapter_manifest,
    write_generated_module,
)

__all__ = [
    "check_generated_module",
    "check_generated_module_detailed",
    "dry_run_generate",
    "generate_adapter_manifest",
    "write_generated_module",
]