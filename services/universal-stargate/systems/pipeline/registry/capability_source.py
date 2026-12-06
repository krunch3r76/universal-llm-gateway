"""Project the live pipeline registry into a capability tree that Stargate uses for capability listing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from capability_tree.capability_urls import capability_url
from capability_tree.members import CapabilityMember
from capability_tree.tree import CapabilityTree

from .handler_declarations import declaration_summary_fields, member_validate_href

if TYPE_CHECKING:
    from ...proxy.stargate_core import StargateProxy
    from .core import PipelineRegistry


class PipelineRegistrySource:
    """Adapter: each registry pipeline becomes one CapabilityMember. This is the only source in this tree."""

    def __init__(self, registry: PipelineRegistry) -> None:
        self._registry = registry

    def name(self) -> str:
        return "pipeline"

    def members(self) -> list[CapabilityMember]:
        out: list[CapabilityMember] = []
        for pipeline_id, spec in self._registry.pipelines.items():
            member_url = capability_url(spec.category, pipeline_id)
            summary = {
                "steps": len(spec.steps),
                "models": sorted(
                    {
                        step.model_ref
                        for step in spec.steps
                        if step.model_ref and step.model_ref != pipeline_id
                    }
                ),
                "domain": spec.domain,
                "version": spec.version,
                "timeout_seconds": spec.options.timeout_seconds,
                "category": spec.category,
                "url": member_url,
            }
            summary.update(
                declaration_summary_fields(
                    spec,
                    member_url,
                    category=spec.category,
                    member_id=pipeline_id,
                )
            )
            summary["links"] = {
                "validate": {"href": member_validate_href(spec.category, pipeline_id)}
            }
            out.append(
                CapabilityMember(
                    id=pipeline_id,
                    category=spec.category,
                    source=self.name(),
                    summary=summary,
                )
            )
        return out


def build_tree(proxy: StargateProxy) -> CapabilityTree:
    """Rebuild the capability tree from the live registry. Empty source when the registry is unset."""
    registry = proxy.pipeline_registry
    if registry is None:
        return CapabilityTree.build(_EmptySource())
    return CapabilityTree.build(PipelineRegistrySource(registry))


class _EmptySource:
    def name(self) -> str:
        return "pipeline"

    def members(self) -> list[CapabilityMember]:
        return []
