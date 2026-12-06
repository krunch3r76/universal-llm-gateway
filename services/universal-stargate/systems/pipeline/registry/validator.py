"""
Pipeline validation logic for the registry subsystem.

Validates pipeline configurations: handler existence, model/prompt references,
DAG cycles, output step validity, and cross-version prompt isolation.
Part of the pipeline registry package.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .core import PipelineRegistry

from universal_logging import get_logger

from ..core.dag import DAGBuilder
from ..core.handlers import HandlerRegistry
from ..core.schemas import PipelineSpec
from .handler_declarations import invalid_handler_declaration_reason

logger = get_logger(__name__)

_RESERVED_CAPABILITY_MEMBER_SEGMENTS: frozenset[str] = frozenset({"openapi.json"})


class PipelineConfigError(Exception):
    """Raised when pipeline configuration validation fails.

    Indicates an issue with the structure, references, or logic within a
    pipeline's YAML configuration, preventing it from being loaded or
    executed correctly. Typically caught during the registry's
    initialization or reload process.
    """

    pass


def _collect_prompt_refs(
    data: dict[str, str | dict[str, Any]],
    prefix: str = "",
) -> list[tuple[str, str]]:
    """Recursively collect (path, value) for prompt_ref* keys."""
    refs: list[tuple[str, str]] = []
    for key, val in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if key.startswith("prompt_ref") and isinstance(val, str):
            refs.append((path, val))
        elif isinstance(val, dict):
            refs.extend(_collect_prompt_refs(val, path))
        return refs


def expected_domain_models_yaml(
    registry: PipelineRegistry, pipeline: PipelineSpec
) -> str:
    """Return the domain-root models.yaml path this pipeline's aliases load from.

    Loader reads only ``{search_path}/{domain}/models.yaml`` — never variant-dir
    copies. Callers use this string in catalog-skip records.
    """
    domain = pipeline.domain
    path_name = pipeline.source_search_path
    base = registry._config_base_dir
    for search_path in registry._search_paths:
        expanded = Path(search_path).expanduser()
        resolved = (
            expanded.resolve()
            if expanded.is_absolute()
            else (base / expanded).resolve()
        )
        resolved_name = resolved.name or str(search_path).strip() or "config"
        if resolved_name == path_name:
            return str(resolved / domain / "models.yaml")
    return f"{path_name}/{domain}/models.yaml"


class PipelineValidator:
    """
    Validates loaded pipeline configurations.

    Checks handler existence, depends_on/inputs references, DAG cycles,
    model_ref/prompt_ref resolution, that a model_ref carries a prompt_ref,
    and cross-version prompt isolation.
    """

    def __init__(self, registry_instance: PipelineRegistry) -> None:
        self._registry = registry_instance

    def _validate_all_pipelines(self) -> None:
        """
        Validate all loaded pipelines.

        Checks:
        - Handler exists for (pipeline.type, step.type)
        - depends_on references valid step IDs
        - No cycles in dependencies
        - model_ref exists in models
        - model_ref has a prompt_ref (a model_ref is an inference model)
        - prompt_ref exists in prompts
        """
        for pipeline_id, pipeline in self._registry.pipelines.items():
            self._registry._validation_errors.extend(
                [f"[{pipeline_id}] {e}" for e in self._validate_pipeline(pipeline)]
            )

    def _remove_invalid_pipelines(self) -> set[str]:
        """
        Remove pipelines with validation errors.

        Extracts pipeline IDs from validation errors and removes them from registry.
        Allows valid pipelines to remain usable despite some invalid configurations.

        Returns:
            Set of removed pipeline IDs for logging/events
        """
        invalid_pipeline_ids = {
            err[1 : err.index("]")]
            for err in self._registry._validation_errors
            if err.startswith("[") and "]" in err
        }

        removed_ids = set()
        for pipeline_id in invalid_pipeline_ids:
            if pipeline_id in self._registry.pipelines:
                del self._registry.pipelines[pipeline_id]
                removed_ids.add(pipeline_id)
                logger.debug(f"Removed invalid pipeline from registry: {pipeline_id}")

        return removed_ids

    def _record_unknown_model_ref(
        self, pipeline: PipelineSpec, step_id: str, alias: str
    ) -> None:
        """Stamp a catalog-skip when an in-YAML alias cannot resolve.

        Distinguishes a missing domain-root models.yaml (the silent-omit class)
        from an alias that is simply absent in an existing file.
        """
        expected = expected_domain_models_yaml(self._registry, pipeline)
        reason = (
            "missing_domain_models_yaml"
            if not Path(expected).is_file()
            else "unknown_model_ref"
        )
        existing = next(
            (
                row
                for row in self._registry._catalog_skips
                if row.get("pipeline_id") == pipeline.id and row.get("alias") == alias
            ),
            None,
        )
        if existing is not None:
            return
        self._registry._catalog_skips.append(
            {
                "pipeline_id": pipeline.id,
                "alias": alias,
                "expected_models_yaml": expected,
                "reason": reason,
                "step": step_id,
            }
        )
        logger.error(
            "Pipeline '%s' catalog skip: alias '%s' unresolved (%s); "
            "expected %s (step %s)",
            pipeline.id,
            alias,
            reason,
            expected,
            step_id,
        )

    def _record_unknown_category(self, pipeline: PipelineSpec) -> None:
        existing = next(
            (
                row
                for row in self._registry._catalog_skips
                if row.get("pipeline_id") == pipeline.id
                and row.get("reason") == "unknown_category"
            ),
            None,
        )
        if existing is not None:
            return
        self._registry._catalog_skips.append(
            {
                "pipeline_id": pipeline.id,
                "reason": "unknown_category",
                "category": pipeline.category,
            }
        )

    def _record_invalid_pipeline_id(self, pipeline: PipelineSpec, detail: str) -> None:
        existing = next(
            (
                row
                for row in self._registry._catalog_skips
                if row.get("pipeline_id") == pipeline.id
                and row.get("reason") == "invalid_pipeline_id"
            ),
            None,
        )
        if existing is not None:
            return
        self._registry._catalog_skips.append(
            {
                "pipeline_id": pipeline.id,
                "reason": "invalid_pipeline_id",
                "detail": detail,
            }
        )

    def _record_invalid_handler_declaration(
        self, pipeline: PipelineSpec, detail: str
    ) -> None:
        existing = next(
            (
                row
                for row in self._registry._catalog_skips
                if row.get("pipeline_id") == pipeline.id
                and row.get("reason") == "invalid_handler_declaration"
            ),
            None,
        )
        if existing is not None:
            return
        self._registry._catalog_skips.append(
            {
                "pipeline_id": pipeline.id,
                "reason": "invalid_handler_declaration",
                "detail": detail,
            }
        )

    def _validate_pipeline(self, pipeline: PipelineSpec) -> list[str]:
        """Validate a single pipeline configuration."""
        errors = []
        if pipeline.id in _RESERVED_CAPABILITY_MEMBER_SEGMENTS:
            self._record_invalid_pipeline_id(
                pipeline, "reserved_capability_member_segment"
            )
            errors.append(
                f"Pipeline '{pipeline.id}': reserved capability member segment"
            )
        if pipeline.category not in self._registry._category_vocabulary:
            self._record_unknown_category(pipeline)
            errors.append(
                f"Pipeline '{pipeline.id}': category {pipeline.category!r} "
                "is not in the vocabulary"
            )
        step_ids = {step.id for step in pipeline.steps}

        if pipeline.id == "rag-search":
            from ..core.conditions import KNOWN_CONDITION_NAMES
            from ..core.step_controls import BANNED_REQUEST_FIELDS

            extra = pipeline.options.model_extra or {}
            for banned in BANNED_REQUEST_FIELDS:
                if banned in extra:
                    errors.append(
                        f"Pipeline '{pipeline.id}': option {banned!r} is not "
                        "in the schema; use step_overrides"
                    )
            for step in pipeline.steps:
                if not step.condition:
                    continue
                if step.condition.strip() not in KNOWN_CONDITION_NAMES:
                    errors.append(
                        f"Step '{step.id}': unknown condition "
                        f"{step.condition.strip()!r}"
                    )

        for step in pipeline.steps:
            # model_ref names the inference model. A call with no prompt_ref
            # has nothing to send, so the pipeline YAML is invalid.
            if step.model_ref and not step.prompt_ref:
                errors.append(
                    f"Step '{step.id}': model_ref '{step.model_ref}' "
                    "requires prompt_ref"
                )

            if step.model_extra and "decision_table" in step.model_extra:
                errors.append(
                    f"Step '{step.id}': decision_table is not supported; "
                    "route with condition on a verdict step and join with "
                    "select_output"
                )

            if step.type == "sub_pipeline":
                continue

            handler_class = HandlerRegistry.get_class(
                pipeline.type, step.type, variant=pipeline.source_variant
            )
            if handler_class is None:
                errors.append(
                    f"Step '{step.id}': No handler for type '{step.type}' "
                    f"in domain '{pipeline.type}' variant '{pipeline.source_variant}'"
                )
            else:
                decl_reason = invalid_handler_declaration_reason(handler_class)
                if decl_reason is not None:
                    self._record_invalid_handler_declaration(pipeline, decl_reason)
                    errors.append(
                        f"Pipeline '{pipeline.id}': invalid handler declaration "
                        f"({decl_reason})"
                    )
                handler = handler_class()
                if hasattr(handler, "validate"):
                    step_errors = handler.validate(step)
                    errors.extend(step_errors)

            if step.model_ref:
                model_ref_to_check = step.model_ref
                # "auto" is a runtime sentinel: model selected dynamically via
                # model_requirements at execution time — not a static registry key.
                if model_ref_to_check == "auto":
                    pass
                elif model_ref_to_check.startswith("optionsNs."):
                    option_key = model_ref_to_check[len("optionsNs.") :]
                    resolved = pipeline.options.get(option_key)
                    if resolved and isinstance(resolved, str):
                        model_ref_to_check = resolved
                    else:
                        errors.append(
                            f"Step '{step.id}': Unknown model_ref '{step.model_ref}' "
                            f"(option '{option_key}' not found in pipeline options)"
                        )
                        continue
                    try:
                        self._registry.get_model_config(
                            model_ref_to_check,
                            domain=pipeline.domain,
                            search_path=pipeline.source_search_path,
                        )
                    except KeyError:
                        self._record_unknown_model_ref(
                            pipeline, step.id, step.model_ref
                        )
                        errors.append(
                            f"Step '{step.id}': Unknown model_ref '{step.model_ref}'"
                        )
                else:
                    try:
                        self._registry.get_model_config(
                            model_ref_to_check,
                            domain=pipeline.domain,
                            search_path=pipeline.source_search_path,
                        )
                    except KeyError:
                        self._record_unknown_model_ref(
                            pipeline, step.id, step.model_ref
                        )
                        errors.append(
                            f"Step '{step.id}': Unknown model_ref '{step.model_ref}'"
                        )

            if step.prompt_ref:
                if not ("{{" in step.prompt_ref and "}}" in step.prompt_ref):
                    try:
                        self._registry.get_prompt(step.prompt_ref)
                    except KeyError:
                        errors.append(
                            f"Step '{step.id}': Unknown prompt_ref '{step.prompt_ref}'"
                        )
                    except ValueError as e:
                        errors.append(f"Step '{step.id}': {e}")

            for dep_id in step.depends_on:
                if dep_id not in step_ids:
                    errors.append(
                        f"Step '{step.id}': depends_on unknown step '{dep_id}'"
                    )

            if step.inputs:
                for input_id in step.inputs:
                    if input_id not in step_ids:
                        errors.append(
                            f"Step '{step.id}': input '{input_id}' is not a valid step"
                        )

        try:
            DAGBuilder(pipeline.steps, validate_only=True).build()
        except ValueError as e:
            errors.append(f"DAG error: {e}")

        output_step_name = (
            pipeline.output.split(".")[0] if "." in pipeline.output else pipeline.output
        )
        if output_step_name not in step_ids:
            errors.append(
                f"Output step '{pipeline.output}' not found in steps "
                f"(expected step name: '{output_step_name}')"
            )

        if pipeline.source_variant:
            expected_prefix = f"{pipeline.type}.{pipeline.source_variant}."
            for step in pipeline.steps:
                if step.type == "sub_pipeline":
                    continue
                all_refs: list[tuple[str, str]] = []
                if step.prompt_ref and "{{" not in step.prompt_ref:
                    all_refs.append(("prompt_ref", step.prompt_ref))
                if step.model_extra:
                    all_refs.extend(_collect_prompt_refs(step.model_extra))
                for field, ref in all_refs:
                    if "{{" in ref:
                        continue
                    if not ref.startswith(expected_prefix):
                        errors.append(
                            f"Step '{step.id}': {field} '{ref}' references "
                            f"outside version namespace '{expected_prefix[:-1]}'"
                        )

        return errors
