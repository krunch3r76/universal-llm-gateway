"""Read optional declaration class attributes from single-step pipeline handlers."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError
from universal_logging import get_logger

from ..core.handlers import HandlerRegistry

if TYPE_CHECKING:
    from ..core.schemas import PipelineSpec

logger = get_logger(__name__)

DECLARATION_ATTR_NAMES: tuple[str, ...] = (
    "args_model",
    "mutates",
    "end_states",
    "next",
    "depends_on_surfaces",
)


def _declared_on_class(handler_class: type) -> list[str]:
    return [name for name in DECLARATION_ATTR_NAMES if name in handler_class.__dict__]


_MAX_SCHEMA_REF_FOLLOWS = 32


def _top_level_schema_type(schema: dict[str, Any]) -> object:
    """Top-level JSON Schema type, following a root ``$ref`` into ``$defs``.

    When the root has no ``type`` and no resolvable ``$ref`` (for example a
    top-level ``oneOf`` / ``anyOf`` union), returns ``None`` so callers fail
    closed as non-object.
    """
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        defs = {}
    seen: set[str] = set()
    current: dict[str, Any] = schema
    for _ in range(_MAX_SCHEMA_REF_FOLLOWS):
        schema_type = current.get("type")
        if schema_type is not None:
            return schema_type
        ref = current.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
            return None
        if ref in seen:
            return None
        seen.add(ref)
        name = ref.removeprefix("#/$defs/")
        resolved = defs.get(name)
        if not isinstance(resolved, dict):
            return None
        current = resolved
    return None


def invalid_handler_declaration_reason(handler_class: type) -> str | None:
    """Return a stable reason code when a declared attribute has the wrong shape."""
    for name in _declared_on_class(handler_class):
        value = handler_class.__dict__[name]
        if name == "args_model":
            if not isinstance(value, type) or not issubclass(value, BaseModel):
                return "args_model_not_basemodel"
            try:
                schema = value.model_json_schema()
            except Exception:
                return "args_model_schema_invalid"
            if _top_level_schema_type(schema) != "object":
                return "args_model_schema_not_object"
        elif name == "mutates":
            if value not in ("read", "write"):
                return "mutates_invalid"
        elif name in ("end_states", "next", "depends_on_surfaces"):
            if not isinstance(value, tuple) or not all(
                isinstance(item, str) for item in value
            ):
                return f"{name}_invalid"
    return None


def resolve_step_handler_class(pipeline: PipelineSpec) -> type | None:
    """Resolve the handler class for a pipeline's sole step.

    Caller checks step count.
    """
    if len(pipeline.steps) != 1:
        return None
    step = pipeline.steps[0]
    if step.type == "sub_pipeline":
        return None
    return HandlerRegistry.get_class(
        pipeline.type, step.type, variant=pipeline.source_variant
    )


def _tuple_field(handler_class: type, name: str) -> list[str] | None:
    if name not in handler_class.__dict__:
        return None
    value = handler_class.__dict__[name]
    return list(value)


def _args_model_schema(handler_class: type) -> dict[str, Any] | None:
    if "args_model" not in handler_class.__dict__:
        return None
    model_cls = handler_class.__dict__["args_model"]
    return model_cls.model_json_schema()


def _member_paths(
    category: str, member_id: str, handler_class: type
) -> dict[str, Any] | None:
    if "args_model" not in handler_class.__dict__:
        return None
    model_cls = handler_class.__dict__["args_model"]
    if not isinstance(model_cls, type) or not issubclass(model_cls, BaseModel):
        return None
    validate_href = member_validate_href(category, member_id)
    return {
        validate_href: {
            "post": {
                "operationId": f"{member_id}_validate",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": model_cls.model_json_schema(),
                        }
                    },
                },
                "responses": {"200": {"description": "validation answer"}},
            }
        }
    }


def _declaration_payload(handler_class: type) -> dict[str, Any]:
    return {
        "args_model_schema": _args_model_schema(handler_class),
        "mutates": handler_class.__dict__.get("mutates"),
        "end_states": _tuple_field(handler_class, "end_states"),
        "next": _tuple_field(handler_class, "next"),
        "depends_on_surfaces": _tuple_field(handler_class, "depends_on_surfaces"),
    }


def _sha256_of(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def declaration_sha256(handler_class: type) -> str:
    return _sha256_of(_declaration_payload(handler_class))


def null_declaration_fields(authority: str) -> dict[str, object]:
    return {
        "paths": None,
        "mutates": None,
        "end_states": None,
        "next": None,
        "depends_on_surfaces": None,
        "authority": authority,
        "declaration_sha256": None,
    }


_NO_SCHEMA_YET_ERROR: dict[str, Any] = {
    "loc": [],
    "msg": "no schema yet",
    "type": "value_error",
}


def member_validate_href(category: str, member_id: str) -> str:
    from capability_tree.capability_urls import capability_url

    return capability_url(category, member_id, "validate")


def resolve_member_declaration(
    pipeline: PipelineSpec,
) -> tuple[str | None, type[BaseModel] | None]:
    """Return ``(declaration_sha256, args_model)`` for one loaded member."""
    if len(pipeline.steps) != 1:
        return None, None
    handler_class = resolve_step_handler_class(pipeline)
    if handler_class is None or not _declared_on_class(handler_class):
        return None, None
    payload = _declaration_payload(handler_class)
    sha = _sha256_of(payload)
    args_model = handler_class.__dict__.get("args_model")
    if args_model is None or not (
        isinstance(args_model, type) and issubclass(args_model, BaseModel)
    ):
        args_model = None
    return sha, args_model


def validate_tree_mode(pipeline: PipelineSpec) -> dict[str, Any]:
    """GET ``{member}/validate``: check the member declaration as loaded."""
    try:
        sha, _args_model = resolve_member_declaration(pipeline)
    except Exception:
        logger.warning(
            "resolve_member_declaration failed for pipeline %s; using no-schema answer",
            getattr(pipeline, "id", "?"),
            exc_info=True,
        )
        return {
            "valid": None,
            "errors": [_NO_SCHEMA_YET_ERROR],
            "declaration_sha256": None,
        }
    if sha is None:
        return {
            "valid": None,
            "errors": [_NO_SCHEMA_YET_ERROR],
            "declaration_sha256": None,
        }
    return {"valid": True, "errors": [], "declaration_sha256": sha}


def _json_safe_validation_errors(exc: ValidationError) -> list[Any]:
    """Pydantic error dicts may embed non-JSON ctx values (e.g. exception objects)."""
    raw = exc.errors(include_url=False)

    def _default(obj: object) -> str:
        # Never echo exception messages (or other object payloads) into the body.
        if isinstance(obj, BaseException):
            return type(obj).__name__
        return type(obj).__name__

    text = json.dumps(raw, default=_default, ensure_ascii=False)
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    return json.loads(text, parse_constant=str)


def validate_payload_mode(
    pipeline: PipelineSpec, body: dict[str, Any]
) -> dict[str, Any]:
    """POST validate: ``model_validate`` candidate args without executing."""
    try:
        sha, args_model = resolve_member_declaration(pipeline)
    except Exception:
        logger.warning(
            "resolve_member_declaration failed for pipeline %s; using no-schema answer",
            getattr(pipeline, "id", "?"),
            exc_info=True,
        )
        return {
            "valid": None,
            "errors": [_NO_SCHEMA_YET_ERROR],
            "declaration_sha256": None,
        }
    if args_model is None:
        return {
            "valid": None,
            "errors": [_NO_SCHEMA_YET_ERROR],
            "declaration_sha256": sha,
        }
    try:
        args_model.model_validate(body)
    except ValidationError as exc:
        try:
            errors = _json_safe_validation_errors(exc)
        except Exception:
            logger.warning(
                "Failed to serialise validation errors for pipeline %s",
                getattr(pipeline, "id", "?"),
                exc_info=True,
            )
            errors = [
                {
                    "type": "errors_unserializable",
                    "loc": [],
                    "msg": "validation failed; error details could not be serialised",
                }
            ]
        return {
            "valid": False,
            "errors": errors,
            "declaration_sha256": sha,
        }
    except Exception:
        logger.warning(
            "args_model.model_validate raised outside ValidationError for pipeline %s",
            getattr(pipeline, "id", "?"),
            exc_info=True,
        )
        return {
            "valid": False,
            "errors": [
                {
                    "type": "validator_raised",
                    "msg": "args validator raised an unexpected error",
                }
            ],
            "declaration_sha256": sha,
        }
    return {"valid": True, "errors": [], "declaration_sha256": sha}


def declaration_summary_fields(
    pipeline: PipelineSpec,
    authority: str,
    *,
    category: str,
    member_id: str,
) -> dict[str, object]:
    """Build L1 describe fields for one capability member summary."""
    try:
        if len(pipeline.steps) != 1:
            return null_declaration_fields(authority)

        handler_class = resolve_step_handler_class(pipeline)
        if handler_class is None or not _declared_on_class(handler_class):
            return null_declaration_fields(authority)

        payload = _declaration_payload(handler_class)
        try:
            paths = _member_paths(category, member_id, handler_class)
        except Exception:
            logger.warning(
                "Failed to build paths for pipeline %s; using paths=null",
                getattr(pipeline, "id", member_id),
                exc_info=True,
            )
            paths = None
        return {
            "paths": paths,
            "mutates": payload["mutates"],
            "end_states": payload["end_states"],
            "next": payload["next"],
            "depends_on_surfaces": payload["depends_on_surfaces"],
            "authority": authority,
            "declaration_sha256": _sha256_of(payload),
        }
    except Exception:
        logger.warning(
            "Failed to build declaration summary for pipeline %s; using null fields",
            getattr(pipeline, "id", "?"),
            exc_info=True,
        )
        return null_declaration_fields(authority)
