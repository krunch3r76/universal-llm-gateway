"""Validate hop --model/--effort against the cursor catalog projection."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Final

_DEFAULT_CATALOG_URL: Final[str] = "http://127.0.0.1:8091/api/v1/cursor/catalog"

# Wire id overrides (card knob name → Molten parameter id). Keep in sync with
# ``services/git_integration_worker/cursor_models.py`` ``_CARD_KNOB_WIRE_ID``.
_CARD_KNOB_WIRE_ID: Final[dict[tuple[str, str], str]] = {
    ("grok-4.7", "effort"): "reasoning_effort",
    ("gemini-4-argon", "effort"): "reasoning_effort",
    ("gemini-4-carbon", "effort"): "reasoning_effort",
    ("gemini-4-hydrogen", "effort"): "reasoning_effort",
    ("gemini-4-neon", "effort"): "reasoning_effort",
    ("muse-wonder-1.0", "effort"): "reasoning_effort",
    ("claude-sonnet-5-5", "effort"): "reasoning_effort",
    ("claude-opus-5-5", "effort"): "reasoning_effort",
    ("claude-fable-5-2", "effort"): "reasoning_effort",
}


def card_knob_wire_id(model_id: str, knob_name: str) -> str:
    """Map a catalog knob name to the wire parameter id (identity when unmapped)."""
    return _CARD_KNOB_WIRE_ID.get((model_id, knob_name), knob_name)


def fetch_cursor_catalog(
    *, url: str | None = None, timeout_s: float = 15.0
) -> dict[str, Any]:
    """GET the GIW cursor catalog JSON."""
    target = (url or _DEFAULT_CATALOG_URL).strip()
    req = urllib.request.Request(target, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read()
    data = json.loads(raw.decode())
    if not isinstance(data, dict):
        raise ValueError("catalog response is not an object")
    return data


def _catalog_models_index(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = catalog.get("models")
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("id"):
            out[str(row["id"])] = row
    return out


def list_catalog_model_ids(catalog: dict[str, Any]) -> list[str]:
    """Sorted model ids from a catalog payload."""
    return sorted(_catalog_models_index(catalog))


def validate_hop_model_effort(
    model_id: str,
    effort: str | None,
    *,
    catalog: dict[str, Any] | None = None,
    catalog_url: str | None = None,
) -> dict[str, Any]:
    """Validate ``model_id`` and optional effort; return Molten ``Ya`` wire shape.

    Raises ``ValueError`` with allowed model list or effort values on failure.
    """
    mid = str(model_id or "").strip()
    if not mid:
        raise ValueError("model id is required")
    cat = catalog if catalog is not None else fetch_cursor_catalog(url=catalog_url)
    index = _catalog_models_index(cat)
    if mid not in index:
        allowed = list_catalog_model_ids(cat)
        raise ValueError(f"unknown model {mid!r}; allowed models: {', '.join(allowed)}")
    row = index[mid]
    knobs = row.get("knobs")
    if not isinstance(knobs, dict):
        knobs = {}
    effort_knob = "effort"
    if effort is not None:
        eff = str(effort).strip()
        if not eff:
            raise ValueError("--effort requires a non-empty value")
        if effort_knob not in knobs:
            raise ValueError(
                f"model {mid!r} has no effort knob; knobs: {sorted(knobs)}"
            )
        accepted = knobs.get(effort_knob)
        if not isinstance(accepted, list):
            accepted = []
        if eff not in accepted:
            raise ValueError(
                f"effort {eff!r} not allowed for model {mid!r}; "
                f"allowed: {', '.join(str(v) for v in accepted)}"
            )
        effort_value = eff
    else:
        default_variant = row.get("default_variant")
        if isinstance(default_variant, dict) and effort_knob in default_variant:
            effort_value = str(default_variant[effort_knob])
        elif effort_knob in knobs and isinstance(knobs[effort_knob], list):
            vals = knobs[effort_knob]
            effort_value = str(vals[0]) if vals else ""
        else:
            effort_value = ""

    params: list[dict[str, str]] = []
    default_variant = row.get("default_variant")
    if not isinstance(default_variant, dict):
        default_variant = {}
    for knob_name, accepted in knobs.items():
        if not isinstance(accepted, list) or not accepted:
            continue
        if knob_name == effort_knob and effort is not None:
            val = effort_value
        elif knob_name in default_variant:
            val = str(default_variant[knob_name])
        else:
            val = str(accepted[0])
        wire_id = card_knob_wire_id(mid, knob_name)
        params.append({"id": wire_id, "value": val})

    if effort is not None and effort_value:
        wire_effort = card_knob_wire_id(mid, effort_knob)
        if not any(p["id"] == wire_effort for p in params):
            params.append({"id": wire_effort, "value": effort_value})

    out: dict[str, Any] = {"id": mid, "params": params}
    return out
