"""Shared result-evidence Pydantic models for pipeline member structured results.

Fleet OpenAPI component keys and JSON Schema emission share one model source
via :func:`shared_component_schemas`.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from admission_common.qualified_scalar import AuthorityClass

_FLEET_KEY_PATTERN = re.compile(r"^[A-Za-z0-9.-]+$")

FLEET_COMPONENT_KEYS: frozenset[str] = frozenset(
    {"ResultEvidence", "ObservedFact", "UnknownFact"}
)

for _fleet_key in FLEET_COMPONENT_KEYS:
    if not _FLEET_KEY_PATTERN.fullmatch(_fleet_key):
        raise ValueError(
            f"FLEET_COMPONENT_KEYS entry {_fleet_key!r} does not match "
            r"^[A-Za-z0-9.-]+$"
        )


class _ForbidExtraModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ObservedFact(_ForbidExtraModel):
    """A fact whose value was read from a named source at a known time."""

    state: Literal["observed"] = "observed"
    value: Any
    source: str = Field(min_length=1)
    as_of: str = Field(min_length=1)
    authority: AuthorityClass | None = None


class UnknownFact(_ForbidExtraModel):
    """A fact that could not be observed; carries an explicit reason, not a value."""

    state: Literal["unknown"] = "unknown"
    reason: str = Field(min_length=1)
    source: str | None = None
    as_of: str | None = None


Fact = Annotated[ObservedFact | UnknownFact, Field(discriminator="state")]


class ResultEvidence(_ForbidExtraModel):
    """Requested vs observed evidence map for one member execution."""

    requested: dict[str, Any]
    observed: dict[str, Fact] = Field(min_length=1)


class ResultEvidenceResult(_ForbidExtraModel):
    """Base for member ``result_model`` types; subclasses may add fields."""

    evidence: ResultEvidence


def shared_component_schemas() -> dict[str, dict[str, Any]]:
    """JSON Schema for each fleet-owned OpenAPI component key."""
    by_key: dict[str, type[BaseModel]] = {
        "ObservedFact": ObservedFact,
        "UnknownFact": UnknownFact,
        "ResultEvidence": ResultEvidence,
    }
    if set(by_key) != set(FLEET_COMPONENT_KEYS):
        raise RuntimeError(
            "shared_component_schemas keys diverged from FLEET_COMPONENT_KEYS"
        )
    return {
        name: by_key[name].model_json_schema() for name in sorted(FLEET_COMPONENT_KEYS)
    }
