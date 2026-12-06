"""SEP-2549 list-cache wire hints for FastMCP server construction."""

from __future__ import annotations

import logging
import os
from typing import Any, Literal

logger = logging.getLogger(__name__)

# Lists are static per process; recycle is the invalidation event — TTL caps post-deploy staleness.
MCP_LIST_CACHE_TTL_S: int = 300
MCP_LIST_CACHE_SCOPE: Literal["private", "public"] = "private"


def fastmcp_list_cache_kwargs() -> dict[str, Any]:
    """Keyword args for ``FastMCP(...)`` cache hints, or empty when disabled."""
    raw = os.environ.get("MCP_LIST_CACHE_TTL_S")
    if raw is not None:
        if raw.strip() == "":
            return {}
        try:
            ttl = int(raw.strip())
        except ValueError:
            logger.warning(
                "MCP_LIST_CACHE_TTL_S=%r is not an integer; list cache hints disabled",
                raw,
            )
            return {}
        if ttl <= 0:
            return {}
    else:
        ttl = MCP_LIST_CACHE_TTL_S
    return {"cache_ttl": ttl, "cache_scope": MCP_LIST_CACHE_SCOPE}
