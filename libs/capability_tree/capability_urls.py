"""Single source for capability API path prefixes and member URLs."""

from __future__ import annotations

CAPABILITIES_API_PREFIX = "/api/v1/capabilities"


def capability_url(*segments: str) -> str:
    """Join path segments onto ``CAPABILITIES_API_PREFIX``."""
    if not segments:
        return CAPABILITIES_API_PREFIX
    return CAPABILITIES_API_PREFIX + "/" + "/".join(segments)


def capability_url_with_origin_suffix(category: str, origin_suffix: str) -> str:
    """Map an upstream origin path onto the capability prefix for one category."""
    return f"{CAPABILITIES_API_PREFIX}/{category}{origin_suffix}"