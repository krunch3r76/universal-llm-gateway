"""Offline tests — workflow registry loader and conformance (P0)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from implement_admission.routing import load_route_policy
from implement_admission.workflow_registry import (
    CHECK_REVIEW_WORKFLOW,
    MECHANICAL_WORKFLOW,
    assert_workflow_registry_boot_conformance,
    duty_conformance_errors,
    embed_workflow_registry_block,
    load_auto_judgment_default_model,
    load_workflow_registry,
    parse_workflow_registry,
    registry_errors,
    render_workflow_registry_block,
    verify_duty_conformance,
    verify_workflow_registry_conformance,
    verify_workflow_registry_drift,
)

pytestmark = pytest.mark.offline


def test_live_file_conformance() -> None:
    assert verify_workflow_registry_conformance() == []


def test_live_duty_conformance() -> None:
    assert verify_duty_conformance() == []


def test_duty_conformance_resolves_missing_path() -> None:
    policy = {
        "workflows": {
            "mechanical_implement": {
                "seat": "cursor-sdk",
                "model": "cursor/composer-2.5",
                "jobs": ["implement"],
            }
        },
        "duties": {
            "ripieno": {
                "resolves": "workflows.ghost",
                "allowed": ["cursor/composer-2.5"],
                "denied": [],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("resolves='workflows.ghost'" in e for e in errors)
    assert any("not found in policy" in e for e in errors)


def test_duty_conformance_resolved_model_not_in_allowed() -> None:
    policy = {
        "workflows": {
            "investigate": {
                "seat": "cursor-sdk",
                "model": "cursor/grok-4.5",
                "jobs": ["investigate"],
            }
        },
        "duties": {
            "investigate": {
                "resolves": "workflows.investigate",
                "allowed": ["cursor/composer-2.5"],
                "denied": [],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("not in allowed eligibility" in e for e in errors)


def test_duty_conformance_resolved_model_denied_by_prefix() -> None:
    policy = {
        "impresario": {
            "critic": {"model": "cdp/opus-5", "effort": "high"},
            "allowed_critics": ["cdp/opus-5"],
        },
        "duties": {
            "critic": {
                "resolves": "impresario.critic",
                "allowed_from": "impresario.allowed_critics",
                "denied": [{"prefix": "cdp/", "reason": "blocked"}],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("matches denied" in e for e in errors)


def test_duty_conformance_denied_missing_reason() -> None:
    policy = {
        "duties": {
            "live_checkout": {
                "resolves": None,
                "allowed": ["cursor/grok-4.5"],
                "denied": [{"model": "cursor/grok-4.7"}],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("must include a reason" in e for e in errors)


def test_duty_conformance_invalid_knob_key() -> None:
    policy = {
        "duties": {
            "live_checkout": {
                "resolves": None,
                "allowed": ["cursor/grok-4.5"],
                "denied": [],
                "knobs": {"effort": "high", "bogus": True},
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("knobs key 'bogus'" in e for e in errors)


def test_duty_conformance_missing_allowed_and_allowed_from() -> None:
    policy = {
        "duties": {
            "live_checkout": {
                "resolves": None,
                "denied": [],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("must have non-empty allowed or allowed_from" in e for e in errors)


def test_duty_conformance_resolved_model_denied_by_exact_model() -> None:
    policy = {
        "workflows": {
            "auto_judgment": {
                "seat": "cursor-sdk",
                "model": "cursor/grok-4.5",
                "jobs": ["answer"],
            }
        },
        "duties": {
            "concertino": {
                "resolves": "workflows.auto_judgment",
                "allowed": ["cursor/grok-4.5"],
                "denied": [
                    {
                        "model": "cursor/grok-4.5",
                        "reason": "blocked for test",
                    }
                ],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("matches denied" in e for e in errors)


def test_duty_conformance_resolved_model_not_in_allowed_from() -> None:
    policy = {
        "impresario": {
            "critic": {"model": "cdp/opus-5.5", "effort": "high"},
            "allowed_critics": ["cursor/composer-2.5"],
        },
        "duties": {
            "critic": {
                "resolves": "impresario.critic",
                "allowed_from": "impresario.allowed_critics",
                "denied": [],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("not in allowed eligibility" in e for e in errors)
    assert any("cdp/opus-5.5" in e for e in errors)


def test_duty_conformance_allowed_from_path_not_found() -> None:
    policy = {
        "duties": {
            "critic": {
                "resolves": None,
                "allowed_from": "impresario.ghost_list",
                "denied": [],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("allowed_from='impresario.ghost_list'" in e for e in errors)
    assert any("not found in policy" in e for e in errors)


def test_duty_conformance_resolves_yields_no_model_string() -> None:
    policy = {
        "impresario": {"allowed_critics": ["cdp/opus-5.5"]},
        "duties": {
            "critic": {
                "resolves": "impresario.allowed_critics",
                "allowed": ["cdp/opus-5.5"],
                "denied": [],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("does not yield a model string" in e for e in errors)


def test_duty_conformance_denied_without_model_or_prefix() -> None:
    policy = {
        "duties": {
            "live_checkout": {
                "resolves": None,
                "allowed": ["cursor/grok-4.5"],
                "denied": [{"reason": "orphan deny rule"}],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("must include model or prefix" in e for e in errors)


def test_duty_conformance_allowed_from_not_a_list() -> None:
    policy = {
        "impresario": {"critic": {"model": "cdp/opus-5.5", "effort": "high"}},
        "duties": {
            "critic": {
                "resolves": None,
                "allowed_from": "impresario.critic",
                "denied": [],
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("must resolve to a list" in e for e in errors)


def test_duty_conformance_exclude_author_family_passes() -> None:
    policy = {
        "duties": {
            "reviewer": {
                "implementation": {
                    "resolves": None,
                    "allowed": ["cursor/grok-4.5"],
                    "denied": [],
                    "constraints": {
                        "approvals": 2,
                        "fresh": True,
                        "exclude_contributors": True,
                        "exclude_author_family": "claude",
                    },
                }
            }
        },
    }
    assert duty_conformance_errors(policy) == []


def test_duty_conformance_unknown_constraint_key() -> None:
    policy = {
        "duties": {
            "reviewer": {
                "plan": {
                    "resolves": None,
                    "allowed": ["cursor/grok-4.5"],
                    "denied": [],
                    "constraints": {"approvals": 1, "bogus": True},
                }
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("constraints key 'bogus'" in e for e in errors)


def test_duty_conformance_consult_only_must_be_bool() -> None:
    policy = {
        "duties": {
            "dramaturg": {
                "resolves": None,
                "allowed": ["cdp/fable-5.1"],
                "denied": [],
                "constraints": {"consult_only": "yes"},
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("consult_only must be a bool" in e for e in errors)


def test_duty_conformance_cost_intent_rejects_unknown_value() -> None:
    policy = {
        "duties": {
            "advisor": {
                "resolves": None,
                "allowed": ["anthropic/claude-sonnet-5-5"],
                "cost_intent": "cheap",
            }
        },
    }
    errors = duty_conformance_errors(policy)
    assert any("cost_intent must be 'deliberate_high_cost'" in e for e in errors)


def test_duty_conformance_cost_intent_accepted() -> None:
    policy = {
        "duties": {
            "advisor": {
                "resolves": None,
                "allowed": ["anthropic/claude-sonnet-5-5"],
                "knobs": {"effort": "high"},
                "cost_intent": "deliberate_high_cost",
            }
        },
    }
    assert duty_conformance_errors(policy) == []


def test_load_auto_judgment_default_model_live() -> None:
    assert (
        load_auto_judgment_default_model(load_route_policy()) == "cursor/grok-4.5"
    )


def test_assert_workflow_registry_boot_conformance_passes() -> None:
    assert_workflow_registry_boot_conformance()


def test_committed_skill_block_is_drift_free() -> None:
    skill = (
        Path(__file__).resolve().parents[2]
        / "cursor-plugins/ulg-ecosystem/skills/consult-routing/SKILL.md"
    )
    policy_path = (
        Path(__file__).resolve().parents[2] / "config/routing/route_policy.yaml"
    )
    assert skill.is_file()
    assert verify_workflow_registry_drift(skill, policy_path=policy_path) is True


def test_valid_models_block_rejects_composer_fast_wire_id() -> None:
    from cursor_capabilities import canonical_cursor_bare_id

    from implement_admission.workflow_registry import _valid_models_block_key

    assert canonical_cursor_bare_id("cursor/composer-2.5-fast") == "composer-2.5-fast"
    assert _valid_models_block_key("composer-2.5-fast") is False


def test_load_live_registry_slots_and_roaming() -> None:
    reg = load_workflow_registry()
    assert set(reg.workflows) == {
        MECHANICAL_WORKFLOW,
        CHECK_REVIEW_WORKFLOW,
        "investigate",
        "auto_judgment",
        "conductor_drive",
    }
    assert reg.roaming_bare_models() == frozenset({"composer-2.5", "grok-4.7"})


def test_parse_raises_on_errors() -> None:
    with pytest.raises(ValueError, match="workflows must be a non-empty mapping"):
        parse_workflow_registry({})


def _base_policy() -> dict:
    return copy.deepcopy(load_route_policy())


def test_r1_workflows_must_be_nonempty_mapping() -> None:
    policy = _base_policy()
    del policy["workflows"]
    errors = registry_errors(policy)
    assert any("workflows must be a non-empty mapping" in e for e in errors)


def test_r1_workflow_entry_must_be_mapping() -> None:
    policy = _base_policy()
    policy["workflows"]["bad"] = "not-a-mapping"
    errors = registry_errors(policy)
    assert any("workflows.bad must be a mapping" in e for e in errors)


def test_r2_invalid_seat() -> None:
    policy = _base_policy()
    policy["workflows"]["investigate"]["seat"] = "unknown-seat"
    errors = registry_errors(policy)
    assert any(
        "workflows.investigate.seat" in e and "unknown-seat" in e for e in errors
    )


def test_r3_invalid_model_for_cursor_sdk_seat() -> None:
    policy = _base_policy()
    policy["workflows"]["investigate"]["model"] = "openai/gpt-5.6-terra"
    errors = registry_errors(policy)
    assert any("workflows.investigate.model" in e for e in errors)


def test_r4_unknown_contract_in_workflow() -> None:
    policy = _base_policy()
    policy["workflows"]["investigate"]["jobs"].append("not-a-contract")
    errors = registry_errors(policy)
    assert any("unknown contract 'not-a-contract'" in e for e in errors)


def test_r4_duplicate_contract_claim() -> None:
    policy = _base_policy()
    policy["workflows"]["auto_judgment"]["jobs"].append("investigate")
    errors = registry_errors(policy)
    assert any("contract 'investigate' claimed by both" in e for e in errors)


def test_r4_unclaimed_contract() -> None:
    policy = _base_policy()
    policy["workflows"]["investigate"]["jobs"] = ["recon", "seed"]
    errors = registry_errors(policy)
    assert any("contract 'investigate' is not claimed" in e for e in errors)


def test_r5_unknown_model_bare_id() -> None:
    policy = _base_policy()
    policy["models"]["not-a-real-model"] = {"roaming": True}
    errors = registry_errors(policy)
    assert any("models.not-a-real-model not a known cursor" in e for e in errors)


def test_r5_allowed_workflows_unknown_slot() -> None:
    policy = _base_policy()
    policy["models"]["composer-2.5"]["allowed_workflows"] = ["ghost-slot"]
    errors = registry_errors(policy)
    assert any(
        "allowed_workflows references unknown workflow 'ghost-slot'" in e
        for e in errors
    )


def test_r6_deprecated_model_without_allowed_workflow() -> None:
    policy = _base_policy()
    policy["models"]["composer-2.5"] = {
        "roaming": True,
        "deprecated": True,
        "allowed_workflows": [],
    }
    errors = registry_errors(policy)
    assert any("deprecated bare id 'composer-2.5'" in e for e in errors)


def test_r7_mechanical_workflow_required() -> None:
    policy = _base_policy()
    del policy["workflows"][MECHANICAL_WORKFLOW]
    errors = registry_errors(policy)
    assert any(
        f"workflows must include {MECHANICAL_WORKFLOW!r} slot" in e for e in errors
    )


def test_hybrid_rejects_non_composer_mechanical_workflow_model() -> None:
    policy = _base_policy()
    policy["impresario"] = copy.deepcopy(policy["impresario"])
    policy["impresario"]["under_substrate"] = "hybrid"
    policy["workflows"][MECHANICAL_WORKFLOW]["model"] = "cursor/grok-4.7"
    errors = registry_errors(policy)
    assert errors
    assert any("workflows.mechanical_implement.model" in e for e in errors)


def test_hybrid_rejects_non_composer_impresario_mechanical() -> None:
    policy = _base_policy()
    policy["impresario"] = copy.deepcopy(policy["impresario"])
    policy["impresario"]["under_substrate"] = "hybrid"
    policy["impresario"]["mechanical"] = {
        "model": "cursor/grok-4.7",
        "effort": "medium",
    }
    errors = registry_errors(policy)
    assert errors
    assert any("impresario.mechanical" in e for e in errors)


def test_r8_contract_effort_missing_block() -> None:
    policy = _base_policy()
    del policy["contract_effort"]
    errors = registry_errors(policy)
    assert any("contract_effort must be a non-empty mapping" in e for e in errors)


def test_r8_contract_effort_unknown_contract() -> None:
    policy = _base_policy()
    policy["contract_effort"]["not-a-contract"] = "medium"
    errors = registry_errors(policy)
    assert any("contract_effort.'not-a-contract'" in e for e in errors)


def test_r8_contract_effort_invalid_rung() -> None:
    policy = _base_policy()
    policy["contract_effort"]["answer"] = "bogus"
    errors = registry_errors(policy)
    assert any("contract_effort.answer='bogus'" in e for e in errors)


def test_r8_contract_effort_unclaimed_canonical() -> None:
    policy = _base_policy()
    del policy["contract_effort"]["answer"]
    errors = registry_errors(policy)
    assert any("contract 'answer' missing from contract_effort" in e for e in errors)


def test_contract_effort_admits_conductor_and_rejects_unknown() -> None:
    policy = _base_policy()
    policy["contract_effort"]["conductor"] = "low"
    policy["contract_effort"]["freeform"] = "low"
    assert registry_errors(policy) == []
    policy["contract_effort"]["not-a-contract"] = "low"
    errors = registry_errors(policy)
    assert any("contract_effort.'not-a-contract'" in e for e in errors)


def test_configured_effort_for_job_reads_table_or_none() -> None:
    reg = load_workflow_registry()
    assert reg.configured_effort_for_job("conductor") == "low"
    assert reg.configured_effort_for_job("freeform") == "low"
    assert reg.configured_effort_for_job("not-a-job") is None


def test_render_workflow_registry_block_lists_live_slots() -> None:
    block = render_workflow_registry_block()
    assert "| check_review |" in block
    assert "| auto_judgment |" in block
    assert "workflows.auto_judgment.model" in block
    assert "GIW Auto lane" in block
    assert "| answer | high |" in block


def test_embed_and_drift_roundtrip(tmp_path: Path) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_text(
        "# Consult Routing\n\n## cursor-sdk model name surfaces\n\n| Surface | SoT |\n"
        "|---|---|\n| foo | bar |\n\n## Next\n",
        encoding="utf-8",
    )
    patched = embed_workflow_registry_block(skill.read_text(encoding="utf-8"))
    skill.write_text(patched, encoding="utf-8")
    assert verify_workflow_registry_drift(skill) is True


def test_workflow_registry_drift_fails_on_divergence(tmp_path: Path) -> None:
    skill = tmp_path / "SKILL.md"
    block = render_workflow_registry_block().replace(
        "auto_judgment", "auto_judgment-stale"
    )
    skill.write_text(f"# skill\n\n{block}\n", encoding="utf-8")
    assert verify_workflow_registry_drift(skill) is False
