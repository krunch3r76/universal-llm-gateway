"""Read optional declaration class attributes from single-step pipeline handlers."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from admission_common.result_evidence import (
    FLEET_COMPONENT_KEYS,
    ResultEvidenceResult,
    shared_component_schemas,
)
from pydantic import BaseModel, ValidationError
from universal_logging import get_logger

from ..core.handlers import HandlerRegistry

if TYPE_CHECKING:
    from ..core.schemas import PipelineSpec

logger = get_logger(__name__)

DECLARATION_ATTR_NAMES: tuple[str, ...] = (
    "args_model",
    "result_model",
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


def _fleet_schema_fragment(schema: dict[str, Any]) -> dict[str, Any]:
    """Compare fleet-owned defs without nested ``$defs`` emission differences."""
    return {key: value for key, value in schema.items() if key != "$defs"}


def _normalize_schema_ref_token(ref: str) -> str:
    if ref.startswith(_COMPONENT_REF_PREFIX):
        return f"#/$defs/{ref.removeprefix(_COMPONENT_REF_PREFIX)}"
    return ref


def _normalize_def_ref_targets_for_compare(node: Any) -> Any:
    """Rewrite component refs to ``#/$defs/`` so shared vs member defs compare equal."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            return {"$ref": _normalize_schema_ref_token(ref)}
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "mapping" and isinstance(value, dict):
                out[key] = {
                    map_key: (
                        {"$ref": _normalize_schema_ref_token(item)}
                        if isinstance(item, str)
                        and (
                            item.startswith(_COMPONENT_REF_PREFIX)
                            or item.startswith("#/$defs/")
                        )
                        else _normalize_def_ref_targets_for_compare(item)
                    )
                    for map_key, item in value.items()
                }
            else:
                out[key] = _normalize_def_ref_targets_for_compare(value)
        return out
    if isinstance(node, list):
        return [_normalize_def_ref_targets_for_compare(item) for item in node]
    if isinstance(node, str) and (
        node.startswith(_COMPONENT_REF_PREFIX) or node.startswith("#/$defs/")
    ):
        return _normalize_schema_ref_token(node)
    return node


def _fleet_schema_fragment_for_compare(schema: dict[str, Any]) -> dict[str, Any]:
    fragment = _fleet_schema_fragment(schema)
    normalized = _normalize_def_ref_targets_for_compare(fragment)
    if isinstance(normalized, dict):
        return normalized
    return fragment


def _def_name_claims_fleet_component_key(def_name: str) -> str | None:
    """Whether a ``$defs`` name is a bare or module-qualified fleet model name."""
    if def_name in FLEET_COMPONENT_KEYS:
        return def_name
    for fleet_key in FLEET_COMPONENT_KEYS:
        if def_name.endswith(f"__{fleet_key}"):
            return fleet_key
    return None


def _fleet_def_rewrite_map(defs: dict[str, Any]) -> dict[str, str]:
    """Map member ``$defs`` names to bare fleet keys when schemas match shared."""
    shared = shared_component_schemas()
    rewrite: dict[str, str] = {}
    for def_name, def_schema in defs.items():
        for fleet_key in FLEET_COMPONENT_KEYS:
            if _fleet_schema_fragment_for_compare(
                def_schema
            ) == _fleet_schema_fragment_for_compare(shared[fleet_key]):
                rewrite[def_name] = fleet_key
                break
    return rewrite


def _fleet_schema_conflict_reason(schema: dict[str, Any]) -> str | None:
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return None
    if "Result" in defs:
        return "result_model_nested_result_name"
    rewrite = _fleet_def_rewrite_map(defs)
    for def_name in defs:
        if _def_name_claims_fleet_component_key(def_name) and def_name not in rewrite:
            return "result_model_fleet_name_conflict"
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
        elif name == "result_model":
            if not isinstance(value, type) or not issubclass(
                value, ResultEvidenceResult
            ):
                return "result_model_not_result_base"
            try:
                result_schema = value.model_json_schema()
            except Exception:
                return "result_model_schema_invalid"
            if handler_class.__dict__.get("mutates") != "read":
                return "result_model_requires_read"
            fleet_reason = _fleet_schema_conflict_reason(result_schema)
            if fleet_reason is not None:
                return fleet_reason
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


def _result_model_schema(handler_class: type) -> dict[str, Any] | None:
    if "result_model" not in handler_class.__dict__:
        return None
    model_cls = handler_class.__dict__["result_model"]
    return model_cls.model_json_schema()


_OPENAPI_SCHEMA_REF_TEMPLATE = "#/components/schemas/{model}"
_COMPONENT_REF_PREFIX = "#/components/schemas/"
_OAS_SEGMENT_LITERAL_RE = re.compile(r"^[A-Za-z0-9.-]$")
_OAS_SEGMENT_ESCAPE_RE = re.compile(r"^[0-9a-f]{2}$")


def _encode_oas_component_segment(segment: str) -> str:
    """Encode one member or model segment for OpenAPI 3.1 ``components.schemas`` keys.

    ASCII letters, digits, ``.``, and ``-`` pass through; every other UTF-8 byte is
    written as ``_`` plus two lowercase hex digits. Raises ``ValueError`` when the
    segment is empty or not strict UTF-8 encodable (unpaired surrogates refused).
    """
    if not segment:
        raise ValueError("openapi component segment must be non-empty")
    try:
        raw = segment.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"openapi component segment {segment!r} is not strict UTF-8 encodable"
        ) from exc
    parts: list[str] = []
    for byte in raw:
        ch = chr(byte)
        if _OAS_SEGMENT_LITERAL_RE.fullmatch(ch):
            parts.append(ch)
        else:
            parts.append(f"_{byte:02x}")
    return "".join(parts)


def _decode_oas_component_segment(encoded: str) -> str:
    """Inverse of :func:`_encode_oas_component_segment` for canonical encoded segments.

    Scans ``_`` escapes (exactly two lowercase hex digits per byte), accepts only
    ``[A-Za-z0-9._-]`` literals, strict UTF-8 decodes the byte buffer, and requires
    re-encoding to match ``encoded``. Raises ``ValueError`` on empty input, illegal
    characters, bad escapes, invalid UTF-8, or non-canonical forms (for example
    ``_61`` for ``a``).
    """
    if not encoded:
        raise ValueError("openapi component segment must be non-empty")
    buf = bytearray()
    index = 0
    length = len(encoded)
    while index < length:
        ch = encoded[index]
        if ch == "_":
            if index + 2 >= length:
                raise ValueError("incomplete openapi component segment escape")
            hex_pair = encoded[index + 1 : index + 3]
            if not _OAS_SEGMENT_ESCAPE_RE.fullmatch(hex_pair):
                raise ValueError("invalid openapi component segment escape")
            buf.append(int(hex_pair, 16))
            index += 3
        elif _OAS_SEGMENT_LITERAL_RE.fullmatch(ch):
            buf.append(ord(ch))
            index += 1
        else:
            raise ValueError("illegal character in openapi component segment")
    try:
        decoded = bytes(buf).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("openapi component segment is not valid UTF-8") from exc
    if _encode_oas_component_segment(decoded) != encoded:
        raise ValueError("openapi component segment is not canonical")
    return decoded


class CategoryOpenApiBuildError(Exception):
    """Raised when a category OpenAPI document cannot be assembled."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def openapi_component_key(member_id: str, model_name: str) -> str:
    """Build the deterministic ``components.schemas`` key for one member model.

    Encodes ``member_id`` and ``model_name`` separately (see
    :func:`_encode_oas_component_segment`) and joins them with exactly one ``__``
    separator. Raises ``ValueError`` when either segment is empty or not encodable.
    """
    return (
        f"{_encode_oas_component_segment(member_id)}"
        f"__{_encode_oas_component_segment(model_name)}"
    )


def openapi_component_key_parts(key: str) -> tuple[str, str]:
    """Split a component key into ``(member_id, model_name)``.

    Splits on the first ``__`` only, decodes each side with
    :func:`_decode_oas_component_segment`, and raises ``ValueError`` when the key
    lacks a separator, either side is empty, or the encoded sides are malformed.
    """
    separator = key.find("__")
    if separator < 0:
        raise ValueError("openapi component key missing __ separator")
    member_encoded = key[:separator]
    model_encoded = key[separator + 2 :]
    if not member_encoded or not model_encoded:
        raise ValueError("openapi component key has empty member or model side")
    return (
        _decode_oas_component_segment(member_encoded),
        _decode_oas_component_segment(model_encoded),
    )


def category_openapi_href(category: str) -> str:
    from capability_tree.capability_urls import capability_url

    return capability_url(category, "openapi.json")


def _rewrite_schema_refs(node: Any, member_id: str) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                if value.startswith(_COMPONENT_REF_PREFIX):
                    model_name = value[len(_COMPONENT_REF_PREFIX) :]
                    out[key] = _COMPONENT_REF_PREFIX + openapi_component_key(
                        member_id, model_name
                    )
                elif value.startswith("#/$defs/"):
                    model_name = value.removeprefix("#/$defs/")
                    out[key] = _COMPONENT_REF_PREFIX + openapi_component_key(
                        member_id, model_name
                    )
                else:
                    out[key] = value
            else:
                out[key] = _rewrite_schema_refs(value, member_id)
        return out
    if isinstance(node, list):
        return [_rewrite_schema_refs(item, member_id) for item in node]
    return node


def _rewrite_one_fleet_or_member_ref(
    ref: str,
    member_id: str,
    fleet_def_rewrite: dict[str, str],
) -> str:
    if ref.startswith(_COMPONENT_REF_PREFIX):
        model_name = ref[len(_COMPONENT_REF_PREFIX) :]
    elif ref.startswith("#/$defs/"):
        model_name = ref.removeprefix("#/$defs/")
    else:
        return ref
    fleet_key = fleet_def_rewrite.get(model_name)
    if fleet_key is not None:
        return _COMPONENT_REF_PREFIX + fleet_key
    if model_name in FLEET_COMPONENT_KEYS:
        return _COMPONENT_REF_PREFIX + model_name
    return _COMPONENT_REF_PREFIX + openapi_component_key(member_id, model_name)


def _rewrite_result_schema_refs(
    node: Any,
    member_id: str,
    fleet_def_rewrite: dict[str, str],
) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                out[key] = _rewrite_one_fleet_or_member_ref(
                    value, member_id, fleet_def_rewrite
                )
            elif key == "mapping" and isinstance(value, dict):
                out[key] = {
                    map_key: (
                        _rewrite_one_fleet_or_member_ref(
                            item, member_id, fleet_def_rewrite
                        )
                        if isinstance(item, str)
                        else item
                    )
                    for map_key, item in value.items()
                }
            else:
                out[key] = _rewrite_result_schema_refs(
                    value, member_id, fleet_def_rewrite
                )
        return out
    if isinstance(node, list):
        return [
            _rewrite_result_schema_refs(item, member_id, fleet_def_rewrite)
            for item in node
        ]
    return node


def _collect_def_ref_targets(node: Any) -> set[str]:
    names: set[str] = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            name = _schema_ref_target_name(ref)
            if name is not None:
                names.add(name)
        mapping = node.get("mapping")
        if isinstance(mapping, dict):
            for item in mapping.values():
                if isinstance(item, str):
                    mapped = _schema_ref_target_name(item)
                    if mapped is not None:
                        names.add(mapped)
        for value in node.values():
            names |= _collect_def_ref_targets(value)
    elif isinstance(node, list):
        for item in node:
            names |= _collect_def_ref_targets(item)
    return names


def _member_result_needed_def_names(
    raw: dict[str, Any],
    defs: dict[str, Any],
    fleet_def_rewrite: dict[str, str],
) -> frozenset[str]:
    """``$defs`` keys referenced from the member result root, excluding carved fleet."""
    needed: set[str] = set()
    frontier = _collect_def_ref_targets(raw)
    while frontier:
        name = frontier.pop()
        if name in fleet_def_rewrite or name in FLEET_COMPONENT_KEYS:
            continue
        if name in needed or name not in defs:
            continue
        needed.add(name)
        frontier |= _collect_def_ref_targets(defs[name])
    return frozenset(needed)


def _raise_fleet_def_name_conflicts(
    defs: dict[str, Any], fleet_def_rewrite: dict[str, str]
) -> None:
    for name in defs:
        claimed = _def_name_claims_fleet_component_key(name)
        if claimed is not None and name not in fleet_def_rewrite:
            raise CategoryOpenApiBuildError(
                "category_openapi_build_failed",
                f"Member result_model $defs entry {name!r} conflicts with fleet schema",
            )


def _fleet_def_ref_to_component(ref: str) -> str:
    if ref.startswith("#/$defs/"):
        name = ref.removeprefix("#/$defs/")
        if name in FLEET_COMPONENT_KEYS:
            return _COMPONENT_REF_PREFIX + name
    return ref


def _schema_ref_target_name(ref: str) -> str | None:
    if ref.startswith("#/$defs/"):
        return ref.removeprefix("#/$defs/")
    if ref.startswith(_COMPONENT_REF_PREFIX):
        return ref[len(_COMPONENT_REF_PREFIX) :]
    return None


def _inline_json_schema_def(
    node: Any, defs: dict[str, Any], *, _seen: set[str] | None = None
) -> Any:
    """Expand non-fleet ``$ref`` targets for fleet OpenAPI emission."""
    if _seen is None:
        _seen = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            name = _schema_ref_target_name(ref)
            if name is not None:
                if name in FLEET_COMPONENT_KEYS:
                    return {"$ref": _COMPONENT_REF_PREFIX + name}
                if name in _seen:
                    raise CategoryOpenApiBuildError(
                        "category_openapi_build_failed",
                        f"Cyclic $defs reference while inlining {name!r}",
                    )
                target = defs.get(name)
                if not isinstance(target, dict):
                    raise CategoryOpenApiBuildError(
                        "category_openapi_build_failed",
                        f"Missing $defs target {name!r} for fleet schema emission",
                    )
                _seen.add(name)
                try:
                    return _inline_json_schema_def(target, defs, _seen=_seen)
                finally:
                    _seen.discard(name)
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "mapping" and isinstance(value, dict):
                out[key] = {
                    map_key: (
                        _fleet_def_ref_to_component(item)
                        if isinstance(item, str) and item.startswith("#/$defs/")
                        else (
                            _inline_json_schema_def({"$ref": item}, defs, _seen=_seen)
                            if isinstance(item, str)
                            and _schema_ref_target_name(item) is not None
                            else _inline_json_schema_def(item, defs, _seen=_seen)
                        )
                    )
                    for map_key, item in value.items()
                }
            else:
                out[key] = _inline_json_schema_def(value, defs, _seen=_seen)
        return out
    if isinstance(node, list):
        return [_inline_json_schema_def(item, defs, _seen=_seen) for item in node]
    return node


def _fleet_openapi_component_schemas() -> dict[str, Any]:
    from admission_common.result_evidence import (
        ObservedFact,
        ResultEvidence,
        UnknownFact,
    )

    fleet_models: dict[str, type[BaseModel]] = {
        "ObservedFact": ObservedFact,
        "UnknownFact": UnknownFact,
        "ResultEvidence": ResultEvidence,
    }
    merged_defs: dict[str, Any] = {}
    fleet_roots: dict[str, dict[str, Any]] = {}
    for key, model in fleet_models.items():
        raw = model.model_json_schema(ref_template=_OPENAPI_SCHEMA_REF_TEMPLATE)
        defs = raw.pop("$defs", None)
        if isinstance(defs, dict):
            merged_defs.update(defs)
        fleet_roots[key] = raw

    return {
        name: _inline_json_schema_def(fleet_roots[name], merged_defs)
        for name in sorted(FLEET_COMPONENT_KEYS)
    }


def _validate_component_schema_key(key: str) -> None:
    """Reserved fleet keys first; decodable keys are member-owned; else fail closed."""
    if key in FLEET_COMPONENT_KEYS:
        return
    try:
        openapi_component_key_parts(key)
    except ValueError as exc:
        raise CategoryOpenApiBuildError(
            "category_openapi_build_failed",
            f"Invalid component schema key {key!r}",
        ) from exc


def _merge_component_schema(
    schemas: dict[str, Any], key: str, value: dict[str, Any]
) -> None:
    _validate_component_schema_key(key)
    if key in schemas and schemas[key] != value:
        raise CategoryOpenApiBuildError(
            "category_openapi_build_failed",
            f"Conflicting component schema for {key!r}",
        )
    schemas[key] = value


def _member_result_openapi_components(
    member_id: str, model_cls: type[BaseModel]
) -> dict[str, Any]:
    """``components.schemas`` entries for one member ``result_model`` (I5)."""
    raw = model_cls.model_json_schema(ref_template=_OPENAPI_SCHEMA_REF_TEMPLATE)
    defs = raw.pop("$defs", None)
    if not isinstance(defs, dict):
        defs = {}
    fleet_def_rewrite = _fleet_def_rewrite_map(defs)
    _raise_fleet_def_name_conflicts(defs, fleet_def_rewrite)
    needed_defs = _member_result_needed_def_names(raw, defs, fleet_def_rewrite)
    components: dict[str, Any] = {}
    result_key = openapi_component_key(member_id, "Result")
    _merge_component_schema(
        components,
        result_key,
        _rewrite_result_schema_refs(raw, member_id, fleet_def_rewrite),
    )
    for model_name in sorted(needed_defs):
        key = openapi_component_key(member_id, model_name)
        _merge_component_schema(
            components,
            key,
            _rewrite_result_schema_refs(defs[model_name], member_id, fleet_def_rewrite),
        )
    return components


def _member_prefixed_openapi_schemas(
    member_id: str, model_cls: type[BaseModel]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return request-body schema and ``components.schemas`` entries for one member."""
    raw = model_cls.model_json_schema(ref_template=_OPENAPI_SCHEMA_REF_TEMPLATE)
    defs = raw.pop("$defs", None)
    if not isinstance(defs, dict):
        defs = {}
    request_schema = _rewrite_schema_refs(raw, member_id)
    components: dict[str, Any] = {}
    for model_name, def_schema in defs.items():
        key = openapi_component_key(member_id, model_name)
        components[key] = _rewrite_schema_refs(def_schema, member_id)
    return request_schema, components


def _validate_operation_path_item(
    member_id: str, request_schema: dict[str, Any]
) -> dict[str, Any]:
    return {
        "post": {
            "operationId": f"{member_id}_validate",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": request_schema,
                    }
                },
            },
            "responses": {"200": {"description": "validation answer"}},
        }
    }


def _member_openapi_path_item(
    category: str,
    member_id: str,
    handler_class: type,
) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    """Validate path item with prefixed component schemas for the category document."""
    if "args_model" not in handler_class.__dict__:
        return None
    model_cls = handler_class.__dict__["args_model"]
    if not isinstance(model_cls, type) or not issubclass(model_cls, BaseModel):
        return None
    request_schema, components = _member_prefixed_openapi_schemas(member_id, model_cls)
    validate_href = member_validate_href(category, member_id)
    return (
        validate_href,
        _validate_operation_path_item(member_id, request_schema),
        components,
    )


def build_category_openapi_document(
    pipelines: dict[str, PipelineSpec],
    category: str,
    description: str,
) -> dict[str, Any]:
    """Build an OpenAPI 3.1 document for one local capability category."""
    paths: dict[str, Any] = {}
    schemas: dict[str, Any] = {}
    category_declares_result_model = False
    for pipeline_id in sorted(pipelines):
        spec = pipelines[pipeline_id]
        if spec.category != category:
            continue
        if len(spec.steps) != 1:
            continue
        handler_class = resolve_step_handler_class(spec)
        if handler_class is None:
            continue
        try:
            built = _member_openapi_path_item(category, pipeline_id, handler_class)
        except Exception as exc:
            raise CategoryOpenApiBuildError(
                "category_openapi_build_failed",
                f"Failed to build OpenAPI for member {pipeline_id!r}",
            ) from exc
        if built is not None:
            href, path_item, member_schemas = built
            paths[href] = path_item
            for key, value in member_schemas.items():
                _merge_component_schema(schemas, key, value)

        if "result_model" in handler_class.__dict__:
            result_cls = handler_class.__dict__["result_model"]
            if isinstance(result_cls, type) and issubclass(result_cls, BaseModel):
                category_declares_result_model = True
                try:
                    result_components = _member_result_openapi_components(
                        pipeline_id, result_cls
                    )
                except Exception as exc:
                    raise CategoryOpenApiBuildError(
                        "category_openapi_build_failed",
                        f"Failed to build result OpenAPI for member {pipeline_id!r}",
                    ) from exc
                for key, value in result_components.items():
                    _merge_component_schema(schemas, key, value)
    if category_declares_result_model:
        for key, value in _fleet_openapi_component_schemas().items():
            _merge_component_schema(schemas, key, value)
    document: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {
            "title": category,
            "description": description,
            "version": "1",
        },
        "paths": paths,
    }
    if schemas:
        document["components"] = {"schemas": schemas}
    return document


def _declaration_payload(handler_class: type) -> dict[str, Any]:
    return {
        "args_model_schema": _args_model_schema(handler_class),
        "result_model_schema": _result_model_schema(handler_class),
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
    """Null L1 describe fields for an undeclared or unreadable member; carries no paths key (D2)."""  # noqa: E501
    return {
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
    """Build L1 describe fields for one capability member summary.

    ``category`` and ``member_id`` are unused by the summary body but kept so
    callers (for example ``capability_source``) do not churn before L2 links.
    """
    _ = (category, member_id)
    try:
        if len(pipeline.steps) != 1:
            return null_declaration_fields(authority)

        handler_class = resolve_step_handler_class(pipeline)
        if handler_class is None or not _declared_on_class(handler_class):
            return null_declaration_fields(authority)

        payload = _declaration_payload(handler_class)
        return {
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
