"""Workflow registry — authority: ``route_policy.yaml`` ``workflows`` / ``models`` / ``contract_effort``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from contract_vocab import CANONICAL_CONTRACTS
from cursor_capabilities import CURSOR_MODEL_CAPABILITIES, canonical_cursor_bare_id
from effort_vocabulary import WIRE_LADDER
from job_vocab import CURSOR_AUTO_ADMITTED_JOBS, GENERATE_ADMITTED_JOBS
from model_id import ModelId

from implement_admission.check_review_substrate import CHECK_REVIEW_API_ROLES
from implement_admission.impresario_policy import impresario_registry_errors
from implement_admission.routing import default_policy_path, load_route_policy

_ULG_ROOT = Path(__file__).resolve().parents[2]
_CONSULT_ROUTING_SKILL_SOT = (
    _ULG_ROOT / "cursor-plugins/ulg-ecosystem/skills/consult-routing/SKILL.md"
)

AUTO_OMIT_CONTRACTS: frozenset[str] = frozenset(CANONICAL_CONTRACTS) | {
    "sketch",
    "conductor",
    "none",
}
MECHANICAL_WORKFLOW = "mechanical_implement"
CHECK_REVIEW_WORKFLOW = "check_review"
AUTO_JUDGMENT_WORKFLOW = "auto_judgment"
_MECHANICAL_OMIT_KEYS = frozenset({"implement", "mechanical", "pure-mechanical"})


@dataclass(frozen=True, slots=True)
class WorkflowBinding:
    slug: str
    seat: str
    model: str
    contracts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ModelPolicy:
    bare_id: str
    roaming: bool = False
    deprecated: bool = False
    allowed_workflows: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkflowRegistry:
    """Parsed workflow registry with contract and roaming lookups."""

    workflows: Mapping[str, WorkflowBinding]
    models: Mapping[str, ModelPolicy]
    contract_effort: Mapping[str, str]

    def workflow_for_contract(self, contract: str) -> WorkflowBinding | None:
        """Return the workflow that claims *contract*, or ``None``."""
        key = (contract or "").strip().lower()
        for binding in self.workflows.values():
            if key in binding.contracts:
                return binding
        return None

    def roaming_bare_models(self) -> frozenset[str]:
        """Bare ids with ``roaming: true`` in the ``models`` block."""
        return frozenset(
            bare_id for bare_id, policy in self.models.items() if policy.roaming
        )

    def default_effort_for_contract(self, contract: str) -> str:
        """Omit/auto effort default for *contract*; fallback ``medium``."""
        key = (contract or "").strip().lower()
        return self.contract_effort.get(key, "medium")

    def configured_effort_for_job(self, job: str) -> str | None:
        """Table row for *job*, or ``None`` when the table has no row."""
        key = (job or "").strip().lower()
        if key not in self.contract_effort:
            return None
        return self.contract_effort[key]


def _valid_models_block_key(bare_id: str) -> bool:
    return bare_id in CURSOR_MODEL_CAPABILITIES


def _workflow_claim_field(entry: Mapping[str, Any]) -> str:
    """Key that holds a workflow's claimed ids.

    Commit 524fe6299 renamed the list to ``jobs``. ``contracts`` remains for
    entries that were not renamed (``check_review`` still carries an empty list).
    """
    if "jobs" in entry:
        return "jobs"
    return "contracts"


def _valid_seats(policy: dict[str, Any]) -> frozenset[str]:
    seats: set[str] = set()
    default_seat = policy.get("default_seat")
    if isinstance(default_seat, str) and default_seat.strip():
        seats.add(default_seat.strip())
    routes = policy.get("routes") or {}
    if isinstance(routes, dict):
        for entries in routes.values():
            if isinstance(entries, dict):
                seats.update(str(k) for k in entries)
    seats.update(CHECK_REVIEW_API_ROLES)
    return frozenset(seats)


def registry_errors(policy: dict[str, Any]) -> list[str]:
    """Collect R1–R8 validation errors; never raises."""
    errors: list[str] = []
    valid_seats = _valid_seats(policy)

    raw_workflows = policy.get("workflows")
    if not isinstance(raw_workflows, dict) or not raw_workflows:
        errors.append("workflows must be a non-empty mapping")
        return errors

    workflow_keys: set[str] = set()
    contract_claims: dict[str, str] = {}

    for slug, entry in raw_workflows.items():
        if not isinstance(slug, str) or not slug.strip():
            errors.append("workflows keys must be non-empty strings")
            continue
        workflow_keys.add(slug)
        if not isinstance(entry, dict):
            errors.append(f"workflows.{slug} must be a mapping")
            continue

        seat = entry.get("seat")
        model = entry.get("model")
        claim_field = _workflow_claim_field(entry)
        contracts_raw = entry.get(claim_field)

        if not isinstance(seat, str) or not seat.strip():
            errors.append(f"workflows.{slug}.seat must be a non-empty string")
            continue
        if seat.strip() not in valid_seats:
            errors.append(
                f"workflows.{slug}.seat={seat!r} not in policy seats {sorted(valid_seats)!r}"
            )

        if not isinstance(model, str) or not model.strip():
            errors.append(f"workflows.{slug}.model must be a non-empty string")
            continue

        try:
            parsed = ModelId.parse(model.strip())
        except ValueError as exc:
            errors.append(f"workflows.{slug}.model={model!r} invalid: {exc}")
            continue

        if slug == CHECK_REVIEW_WORKFLOW and parsed.backend_type == "cloud_api":
            if seat.strip() not in CHECK_REVIEW_API_ROLES:
                errors.append(
                    f"workflows.{slug} with cloud_api model requires seat in "
                    f"{sorted(CHECK_REVIEW_API_ROLES)!r}, got {seat!r}"
                )
        elif seat.strip() == "cursor-sdk" and parsed.backend_type == "cursor_sdk":
            try:
                bare = canonical_cursor_bare_id(model.strip())
            except ValueError as exc:
                errors.append(
                    f"workflows.{slug}.model={model!r} bare id invalid: {exc}"
                )
                bare = None
            if bare is not None and bare not in CURSOR_MODEL_CAPABILITIES:
                errors.append(
                    f"workflows.{slug}.model bare id {bare!r} not in CURSOR_MODEL_CAPABILITIES"
                )
        elif seat.strip() == "cursor-sdk":
            errors.append(
                f"workflows.{slug}.model={model!r} must be cursor_sdk when seat=cursor-sdk"
            )

        if not isinstance(contracts_raw, list):
            errors.append(f"workflows.{slug}.{claim_field} must be a list")
            contracts: tuple[str, ...] = ()
        else:
            contract_items: list[str] = []
            for item in contracts_raw:
                if not isinstance(item, str) or not item.strip():
                    errors.append(
                        f"workflows.{slug}.{claim_field} entries must be non-empty strings"
                    )
                    continue
                contract_items.append(item.strip().lower())
            contracts = tuple(contract_items)
            for contract in contracts:
                if contract not in AUTO_OMIT_CONTRACTS:
                    errors.append(
                        f"workflows.{slug}.{claim_field} contains unknown contract {contract!r}"
                    )
                prior = contract_claims.get(contract)
                if prior is not None:
                    errors.append(
                        f"contract {contract!r} claimed by both workflows.{prior} "
                        f"and workflows.{slug}"
                    )
                else:
                    contract_claims[contract] = slug

    for contract in sorted(AUTO_OMIT_CONTRACTS):
        if contract not in contract_claims:
            errors.append(f"contract {contract!r} is not claimed by any workflow")

    raw_models = policy.get("models")
    parsed_models: dict[str, ModelPolicy] = {}
    if raw_models is not None:
        if not isinstance(raw_models, dict):
            errors.append("models must be a mapping when present")
        else:
            for bare_id, model_entry in raw_models.items():
                if not isinstance(bare_id, str) or not bare_id.strip():
                    errors.append("models keys must be non-empty strings")
                    continue
                bare = bare_id.strip()
                if not _valid_models_block_key(bare):
                    errors.append(
                        f"models.{bare} not a known cursor capability"
                    )
                if not isinstance(model_entry, dict):
                    errors.append(f"models.{bare} must be a mapping")
                    continue

                roaming = model_entry.get("roaming", False)
                deprecated = model_entry.get("deprecated", False)
                allowed_raw = model_entry.get("allowed_workflows")

                if not isinstance(roaming, bool):
                    errors.append(f"models.{bare}.roaming must be a bool")
                    roaming = False
                if not isinstance(deprecated, bool):
                    errors.append(f"models.{bare}.deprecated must be a bool")
                    deprecated = False

                allowed: tuple[str, ...] = ()
                if allowed_raw is not None:
                    if not isinstance(allowed_raw, list):
                        errors.append(f"models.{bare}.allowed_workflows must be a list")
                    else:
                        allowed_items: list[str] = []
                        for wf in allowed_raw:
                            if not isinstance(wf, str) or not wf.strip():
                                errors.append(
                                    f"models.{bare}.allowed_workflows entries must be strings"
                                )
                                continue
                            wf_slug = wf.strip()
                            if wf_slug not in workflow_keys:
                                errors.append(
                                    f"models.{bare}.allowed_workflows references unknown "
                                    f"workflow {wf_slug!r}"
                                )
                            allowed_items.append(wf_slug)
                        allowed = tuple(allowed_items)

                parsed_models[bare] = ModelPolicy(
                    bare_id=bare,
                    roaming=roaming,
                    deprecated=deprecated,
                    allowed_workflows=allowed,
                )

    for slug, entry in raw_workflows.items():
        if not isinstance(entry, dict):
            continue
        model = entry.get("model")
        if not isinstance(model, str):
            continue
        try:
            bare = canonical_cursor_bare_id(model.strip())
        except ValueError:
            continue
        model_policy = parsed_models.get(bare)
        if model_policy is not None and model_policy.deprecated:
            if slug not in model_policy.allowed_workflows:
                errors.append(
                    f"workflows.{slug}.model uses deprecated bare id {bare!r} "
                    f"but {slug!r} not in models.{bare}.allowed_workflows"
                )

    if MECHANICAL_WORKFLOW not in workflow_keys:
        errors.append(f"workflows must include {MECHANICAL_WORKFLOW!r} slot")
    if CHECK_REVIEW_WORKFLOW not in workflow_keys:
        errors.append(f"workflows must include {CHECK_REVIEW_WORKFLOW!r} slot")

    valid_effort = frozenset(WIRE_LADDER)
    raw_effort = policy.get("contract_effort")
    if not isinstance(raw_effort, dict) or not raw_effort:
        errors.append("contract_effort must be a non-empty mapping")
    else:
        seen_effort: set[str] = set()
        for contract, effort in raw_effort.items():
            if not isinstance(contract, str) or not contract.strip():
                errors.append("contract_effort keys must be non-empty strings")
                continue
            ckey = contract.strip().lower()
            accepted_keys = (
                frozenset(CANONICAL_CONTRACTS)
                | CURSOR_AUTO_ADMITTED_JOBS
                | GENERATE_ADMITTED_JOBS
            )
            if ckey not in accepted_keys:
                errors.append(
                    f"contract_effort.{ckey!r} is not a canonical contract or admitted job"
                )
            if not isinstance(effort, str) or not effort.strip():
                errors.append(f"contract_effort.{ckey} must be a non-empty string")
                continue
            erung = effort.strip().lower()
            if erung not in valid_effort:
                errors.append(
                    f"contract_effort.{ckey}={effort!r} not in {sorted(valid_effort)!r}"
                )
            seen_effort.add(ckey)
        for contract in CANONICAL_CONTRACTS:
            if contract not in seen_effort:
                errors.append(f"contract {contract!r} missing from contract_effort")

    errors.extend(impresario_registry_errors(policy))

    return errors


def parse_workflow_registry(policy: dict[str, Any]) -> WorkflowRegistry:
    """Parse *policy* into a registry; raise ``ValueError`` when invalid."""
    errors = registry_errors(policy)
    if errors:
        raise ValueError("\n".join(errors))

    raw_workflows = policy["workflows"]
    workflows: dict[str, WorkflowBinding] = {}
    for slug, entry in raw_workflows.items():
        contracts_raw = entry.get(_workflow_claim_field(entry)) or []
        contracts = tuple(str(c).strip().lower() for c in contracts_raw)
        workflows[str(slug)] = WorkflowBinding(
            slug=str(slug),
            seat=str(entry["seat"]).strip(),
            model=str(entry["model"]).strip(),
            contracts=contracts,
        )

    raw_models = policy.get("models") or {}
    models: dict[str, ModelPolicy] = {}
    if isinstance(raw_models, dict):
        for bare_id, model_entry in raw_models.items():
            if not isinstance(model_entry, dict):
                continue
            allowed_raw = model_entry.get("allowed_workflows") or ()
            allowed = tuple(str(w).strip() for w in allowed_raw)
            models[str(bare_id).strip()] = ModelPolicy(
                bare_id=str(bare_id).strip(),
                roaming=bool(model_entry.get("roaming", False)),
                deprecated=bool(model_entry.get("deprecated", False)),
                allowed_workflows=allowed,
            )

    raw_effort = policy.get("contract_effort") or {}
    contract_effort: dict[str, str] = {}
    if isinstance(raw_effort, dict):
        for contract, effort in raw_effort.items():
            if isinstance(contract, str) and isinstance(effort, str):
                contract_effort[contract.strip().lower()] = effort.strip().lower()

    return WorkflowRegistry(
        workflows=workflows,
        models=models,
        contract_effort=contract_effort,
    )


@lru_cache(maxsize=4)
def load_workflow_registry(path: Path | None = None) -> WorkflowRegistry:
    """Load and parse the workflow registry from disk (process-cached)."""
    policy_path = path or default_policy_path()
    return parse_workflow_registry(load_route_policy(policy_path))


def resolve_omit_model(
    *,
    contract: str | None = None,
    job: str | None = None,
) -> tuple[str, str]:
    """Return ``(model, workflow_slug)`` for omitted ``model`` on generate/admit."""
    registry = load_workflow_registry()
    key = (job or contract or "").strip().lower()
    if key in _MECHANICAL_OMIT_KEYS:
        binding = registry.workflows.get(MECHANICAL_WORKFLOW)
        if binding is None or not binding.model:
            raise ValueError("sdk_generate_model_invalid")
        return binding.model, MECHANICAL_WORKFLOW
    wf = registry.workflow_for_contract(key) if key else None
    if wf is not None:
        return wf.model, wf.slug
    policy = load_route_policy()
    return load_auto_judgment_default_model(policy), AUTO_JUDGMENT_WORKFLOW


def load_auto_judgment_default_model(policy: dict[str, Any]) -> str:
    """Return cursor-sdk omit-model default from ``workflows.auto_judgment``."""
    workflows = policy.get("workflows")
    if not isinstance(workflows, dict):
        raise ValueError("route policy missing workflows mapping")
    entry = workflows.get(AUTO_JUDGMENT_WORKFLOW)
    if not isinstance(entry, dict):
        raise ValueError(f"route policy missing workflows.{AUTO_JUDGMENT_WORKFLOW}")
    model = entry.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError(
            f"workflows.{AUTO_JUDGMENT_WORKFLOW}.model must be a non-empty string"
        )
    return model.strip()


_ALLOWED_DUTY_KNOB_KEYS = frozenset({"effort", "fast"})
_ALLOWED_DUTY_CONSTRAINT_KEYS = frozenset(
    {
        "approvals",
        "fresh",
        "exclude_contributors",
        "exclude_author_family",
        "consult_only",
    }
)
_ALLOWED_DUTY_COST_INTENT = "deliberate_high_cost"


def _policy_value_at_dotted_path(policy: dict[str, Any], dotted: str) -> Any:
    cur: Any = policy
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _model_at_resolves_path(policy: dict[str, Any], resolves: str) -> str | None:
    target = _policy_value_at_dotted_path(policy, resolves)
    if target is None:
        return None
    if isinstance(target, dict):
        model = target.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
    return None


def _duty_model_strings(allowed_raw: list[Any]) -> list[str]:
    models: list[str] = []
    for entry in allowed_raw:
        if isinstance(entry, str) and entry.strip():
            models.append(entry.strip())
    return models


def _model_denied(model: str, denied_raw: list[Any]) -> bool:
    for entry in denied_raw:
        if not isinstance(entry, dict):
            continue
        exact = entry.get("model")
        if isinstance(exact, str) and exact.strip() == model:
            return True
        prefix = entry.get("prefix")
        if isinstance(prefix, str) and prefix.strip() and model.startswith(prefix.strip()):
            return True
    return False


def _collect_duty_leaves(
    node: Any, prefix: str, out: list[tuple[str, dict[str, Any]]]
) -> None:
    if not isinstance(node, dict):
        return
    duty_keys = {
        "resolves",
        "allowed",
        "allowed_from",
        "denied",
        "knobs",
        "constraints",
        "note",
        "cost_intent",
    }
    if duty_keys & node.keys():
        out.append((prefix, node))
        return
    for key, child in node.items():
        if not isinstance(key, str):
            continue
        child_path = f"{prefix}.{key}" if prefix else key
        _collect_duty_leaves(child, child_path, out)


def duty_conformance_errors(policy: dict[str, Any]) -> list[str]:
    """Validate ``duties`` block; never raises."""
    errors: list[str] = []
    raw_duties = policy.get("duties")
    if raw_duties is None:
        return errors
    if not isinstance(raw_duties, dict):
        errors.append("duties must be a mapping when present")
        return errors

    leaves: list[tuple[str, dict[str, Any]]] = []
    _collect_duty_leaves(raw_duties, "duties", leaves)

    for duty_path, duty in leaves:
        if not isinstance(duty, dict):
            errors.append(f"{duty_path} must be a mapping")
            continue

        allowed_raw = duty.get("allowed")
        allowed_from = duty.get("allowed_from")
        if allowed_from is not None:
            if not isinstance(allowed_from, str) or not allowed_from.strip():
                errors.append(f"{duty_path}.allowed_from must be a non-empty dotted path")
            else:
                from_path = allowed_from.strip()
                from_val = _policy_value_at_dotted_path(policy, from_path)
                if from_val is None:
                    errors.append(
                        f"{duty_path}.allowed_from={allowed_from!r} not found in policy"
                    )
                elif not isinstance(from_val, list):
                    errors.append(
                        f"{duty_path}.allowed_from={allowed_from!r} must resolve to a list"
                    )
        if allowed_raw is not None:
            if not isinstance(allowed_raw, list) or not allowed_raw:
                errors.append(f"{duty_path}.allowed must be a non-empty list when present")
        if allowed_from is None and (allowed_raw is None or allowed_raw == []):
            errors.append(f"{duty_path} must have non-empty allowed or allowed_from")

        denied_raw = duty.get("denied")
        if denied_raw is None:
            denied_list: list[Any] = []
        elif not isinstance(denied_raw, list):
            errors.append(f"{duty_path}.denied must be a list when present")
            denied_list = []
        else:
            denied_list = denied_raw
            for i, entry in enumerate(denied_list):
                if not isinstance(entry, dict):
                    errors.append(f"{duty_path}.denied[{i}] must be a mapping")
                    continue
                reason = entry.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    errors.append(f"{duty_path}.denied[{i}] must include a reason")
                exact = entry.get("model")
                prefix = entry.get("prefix")
                has_model = isinstance(exact, str) and exact.strip()
                has_prefix = isinstance(prefix, str) and prefix.strip()
                if not has_model and not has_prefix:
                    errors.append(
                        f"{duty_path}.denied[{i}] must include model or prefix"
                    )

        knobs = duty.get("knobs")
        if knobs is not None:
            if not isinstance(knobs, dict):
                errors.append(f"{duty_path}.knobs must be a mapping when present")
            else:
                for key in knobs:
                    if key not in _ALLOWED_DUTY_KNOB_KEYS:
                        errors.append(
                            f"{duty_path}.knobs key {key!r} not in "
                            f"{sorted(_ALLOWED_DUTY_KNOB_KEYS)!r}"
                        )

        constraints = duty.get("constraints")
        if constraints is not None:
            if not isinstance(constraints, dict):
                errors.append(f"{duty_path}.constraints must be a mapping when present")
            else:
                for key, value in constraints.items():
                    if key not in _ALLOWED_DUTY_CONSTRAINT_KEYS:
                        errors.append(
                            f"{duty_path}.constraints key {key!r} not in "
                            f"{sorted(_ALLOWED_DUTY_CONSTRAINT_KEYS)!r}"
                        )
                    elif key == "consult_only" and not isinstance(value, bool):
                        errors.append(
                            f"{duty_path}.constraints.consult_only must be a bool"
                        )

        cost_intent = duty.get("cost_intent")
        if cost_intent is not None:
            if cost_intent != _ALLOWED_DUTY_COST_INTENT:
                errors.append(
                    f"{duty_path}.cost_intent must be {_ALLOWED_DUTY_COST_INTENT!r}, "
                    f"got {cost_intent!r}"
                )

        resolves = duty.get("resolves")
        if resolves is None:
            continue
        if not isinstance(resolves, str):
            errors.append(f"{duty_path}.resolves must be a string or null")
            continue
        if resolves.strip().lower() == "null" or not resolves.strip():
            continue

        res_path = resolves.strip()
        if _policy_value_at_dotted_path(policy, res_path) is None:
            errors.append(f"{duty_path}.resolves={res_path!r} not found in policy")
            continue

        resolved_model = _model_at_resolves_path(policy, res_path)
        if resolved_model is None:
            errors.append(
                f"{duty_path}.resolves={res_path!r} does not yield a model string"
            )
            continue

        allowed_models: list[str] = []
        if isinstance(allowed_raw, list):
            allowed_models.extend(_duty_model_strings(allowed_raw))
        if isinstance(allowed_from, str) and allowed_from.strip():
            from_val = _policy_value_at_dotted_path(policy, allowed_from.strip())
            if isinstance(from_val, list):
                for item in from_val:
                    if isinstance(item, str) and item.strip():
                        allowed_models.append(item.strip())

        if resolved_model not in allowed_models:
            errors.append(
                f"{duty_path}: model {resolved_model!r} from {res_path!r} "
                f"not in allowed eligibility"
            )
        if _model_denied(resolved_model, denied_list):
            errors.append(
                f"{duty_path}: model {resolved_model!r} from {res_path!r} "
                "matches denied"
            )

    return errors


def verify_duty_conformance(*, policy_path: Path | None = None) -> list[str]:
    """Duty conformance gate — returns error strings (empty when valid)."""
    path = policy_path or default_policy_path()
    policy = load_route_policy(path)
    return duty_conformance_errors(policy)


def verify_workflow_registry_conformance(
    *, policy_path: Path | None = None
) -> list[str]:
    """Conformance gate — returns error strings (empty when live file is valid)."""
    path = policy_path or default_policy_path()
    policy = load_route_policy(path)
    errors = registry_errors(policy)
    return errors


def assert_workflow_registry_boot_conformance(
    *, policy_path: Path | None = None
) -> None:
    """Deploy-time refusal — raise when the live registry is invalid."""
    errors = verify_workflow_registry_conformance(policy_path=policy_path)
    if errors:
        raise ValueError(
            "workflow registry boot conformance failed:\n" + "\n".join(errors)
        )


_WORKFLOW_REGISTRY_MARKER_START = "<!-- workflow-registry:v1:start -->"
_WORKFLOW_REGISTRY_MARKER_END = "<!-- workflow-registry:v1:end -->"
_SKILL_EMBED_ANCHOR = "## cursor-sdk model name surfaces"


def render_workflow_registry_block(policy: dict[str, Any] | None = None) -> str:
    """Render the workflow-registry table block from ``route_policy.yaml``."""
    loaded = policy or load_route_policy()
    lines = [
        _WORKFLOW_REGISTRY_MARKER_START,
        "### Workflow registry (generated from config/routing/route_policy.yaml)",
        "",
        f"- **policy_version:** `{loaded.get('policy_version', '')}`",
        "",
        "**Stargate omit-model default:** `workflows.auto_judgment.model` (same SOT as",
        "GIW Auto lane `resolve_desired_model(auto)` for judgment contracts).",
        "",
        "| workflow | seat | model | contracts |",
        "|---|---|---|---|",
    ]
    workflows = loaded.get("workflows") or {}
    for slug, entry in sorted(workflows.items()):
        if not isinstance(entry, dict):
            continue
        contracts = entry.get(_workflow_claim_field(entry)) or []
        contract_cell = ", ".join(str(c) for c in contracts) if contracts else "—"
        lines.append(
            f"| {slug} | {entry.get('seat', '')} | {entry.get('model', '')} | "
            f"{contract_cell} |"
        )
    models = loaded.get("models") or {}
    roaming = [
        bare_id
        for bare_id, entry in sorted(models.items())
        if isinstance(entry, dict) and entry.get("roaming")
    ]
    if roaming:
        lines.extend(
            ["", "**Roaming bare ids:** " + ", ".join(f"`{b}`" for b in roaming)]
        )
    effort = loaded.get("contract_effort") or {}
    if isinstance(effort, dict) and effort:
        lines.extend(
            [
                "",
                "**contract_effort** (omit/auto defaults; contract-keyed, not per-workflow):",
                "",
                "| contract | effort |",
                "|---|---|",
            ]
        )
        for contract, erung in sorted(effort.items()):
            lines.append(f"| {contract} | {erung} |")
    lines.append(_WORKFLOW_REGISTRY_MARKER_END)
    return "\n".join(lines)


def verify_workflow_registry_drift(
    skill_path: Path,
    *,
    policy_path: Path | None = None,
) -> bool:
    """Return True when the skill embed matches the machine-readable registry."""
    expected = render_workflow_registry_block(load_route_policy(policy_path))
    text = skill_path.read_text(encoding="utf-8")
    if expected in text:
        return True
    start = text.find(_WORKFLOW_REGISTRY_MARKER_START)
    end = text.find(_WORKFLOW_REGISTRY_MARKER_END)
    if start == -1 or end == -1:
        return False
    embedded = text[start : end + len(_WORKFLOW_REGISTRY_MARKER_END)]
    return embedded.strip() == expected.strip()


def embed_workflow_registry_block(
    text: str, policy: dict[str, Any] | None = None
) -> str:
    """Replace or insert the generated workflow-registry block in skill markdown."""
    block = render_workflow_registry_block(policy)
    start = text.find(_WORKFLOW_REGISTRY_MARKER_START)
    end = text.find(_WORKFLOW_REGISTRY_MARKER_END)
    if start != -1 and end != -1:
        return text[:start] + block + text[end + len(_WORKFLOW_REGISTRY_MARKER_END) :]
    anchor = text.find(_SKILL_EMBED_ANCHOR)
    if anchor == -1:
        msg = f"skill body missing anchor {_SKILL_EMBED_ANCHOR!r}"
        raise ValueError(msg)
    next_heading = text.find("\n## ", anchor + len(_SKILL_EMBED_ANCHOR))
    if next_heading == -1:
        return text.rstrip() + "\n\n" + block + "\n"
    return text[:next_heading].rstrip() + "\n\n" + block + "\n" + text[next_heading:]
