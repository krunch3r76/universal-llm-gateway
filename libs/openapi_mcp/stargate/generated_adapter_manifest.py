"""Generated MCP adapter manifest — do not edit by hand.

Regenerate:
  python scripts/openapi_mcp_codegen.py --write-openapi --service stargate
  python scripts/openapi_mcp_codegen.py --write --service stargate
  python scripts/openapi_mcp_codegen.py --check --service stargate
"""

from __future__ import annotations

OPENAPI_SHA256 = "5cb9cd2b2e135546cc20c5b1b262f09785812144186d541d2ad1fbef7d7a9c6a"
FACADE_TOOL = "pipeline"
SERVED_OPS: dict[str, dict[str, str]] = {
    "read": {
        "method": "GET",
        "path": "/api/v1/capabilities/handles/{handle}",
        "operation_id": "job_handle_read",
    },
}
NON_BINDING_PATH_FINGERPRINTS: dict[str, str] = {
    "@components": "2f14d2aedf23708c775a89efd711cae4e7b5d08200d1b64bf6428488c1f1aa97",
    "@info": "1417e3d998afc81915c0e943cc41b45ecbb0ac036c908a83d15dc1209dad9aa4",
    "DELETE /api/v1/capabilities/{category}/{member}": "1b1eabe9d1165d5969b2c734494706d8a49683a4d201db88cabc41c41b8e1a0a",
    "DELETE /api/v1/capabilities/{first}": "f3b30bf039273a04fc4d9276e9cee4ac2cdb4538c5484d2d239b34cc65f0190d",
    "GET /api/v1/capabilities": "f4a1061b85d86ac5ac68e0bd749b59031aaedfca8e186bdff56449a414f90f8f",
    "GET /api/v1/capabilities/{category}/{member}": "1b1eabe9d1165d5969b2c734494706d8a49683a4d201db88cabc41c41b8e1a0a",
    "GET /api/v1/capabilities/{first}": "f3b30bf039273a04fc4d9276e9cee4ac2cdb4538c5484d2d239b34cc65f0190d",
    "POST /api/v1/capabilities/{category}/{member}": "1b1eabe9d1165d5969b2c734494706d8a49683a4d201db88cabc41c41b8e1a0a",
    "POST /api/v1/capabilities/{first}": "f3b30bf039273a04fc4d9276e9cee4ac2cdb4538c5484d2d239b34cc65f0190d",
}
