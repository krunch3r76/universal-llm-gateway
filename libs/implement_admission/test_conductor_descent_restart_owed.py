"""Descent walk and restart_owed closeout line (friction a:37762)."""

from __future__ import annotations

from pathlib import Path

import pytest

from implement_admission.conductor_descent import LineageView, descends_from_conductor
from implement_admission.conductor_materialize import (
    RematerializeContext,
    materialize_conductor,
)
from implement_admission.conductor_no_restart import (
    G7_RESTART_OWED_RULE,
    NO_RESTART_LINE,
)
from implement_admission.restart_owed import restart_owed_line
from services.git_integration_worker.cursor_sdk_packet import resolve_prompt_preamble

# Pre-ruling absolute ban text; regression guard (Kaywan 2026-12-05).
_OLD_NO_RESTART_BAN_FRAGMENT = "the operator seat restarts after G7 land"

pytestmark = pytest.mark.offline

_REPO = Path(__file__).resolve().parents[2]
_SKILL_REFS = (
    _REPO / "cursor-plugins/ulg-ecosystem/skills/conductor/reference-packet.md",
    _REPO
    / "cursor-plugins/ulg-ecosystem/skills/conductor/reference-run-to-completion.md",
)


class _StubCortex:
    def entity_get(self, entity_id: str, **kwargs: object) -> dict:
        return {
            "id": entity_id,
            "name": "Layer conductor unify",
            "attributes": {"density_triage": "judgment_required"},
        }

    def list_relationships(self, entity_id: str, *, type_id: str | None = None) -> list:
        _ = entity_id, type_id
        return []


def test_two_level_nest_and_hop_successor() -> None:
    rows = {
        "leaf": LineageView(contract="implement", nest_under="mid"),
        "mid": LineageView(contract="implement", nest_under="cond"),
        "cond": LineageView(contract="conductor"),
        "hop": LineageView(contract="freeform", hop_from="cond"),
        "plain": LineageView(contract="implement"),
    }

    def lookup(dispatch_id: str) -> LineageView | None:
        return rows.get(dispatch_id)

    assert descends_from_conductor("leaf", lookup) is True
    assert descends_from_conductor("hop", lookup) is True
    assert descends_from_conductor("cond", lookup) is True
    assert descends_from_conductor("plain", lookup) is False
    assert descends_from_conductor("", lookup) is False


def test_restart_owed_implement_admission_includes_stargate() -> None:
    """S1 a:37762: Stargate executes conductor_materialize in-process."""
    text = restart_owed_line(["libs/implement_admission/conductor_materialize.py"])
    assert text == "restart_owed: git_integration_worker, stargate"


def test_restart_owed_capability_tree_is_stargate() -> None:
    """a:37769: stargate is the sole runtime importer of capability_tree."""
    text = restart_owed_line(["libs/capability_tree/vocabulary.py"])
    assert text == "restart_owed: stargate"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            "libs/consult_substrate_notice.py",
            "restart_owed: git_integration_worker, stargate",
        ),
        (
            "libs/continuity_tape/__init__.py",
            "restart_owed: mcp, stargate",
        ),
        ("libs/cursor_bridge/__init__.py", "restart_owed: mcp"),
        ("libs/g6_review_class.py", "restart_owed: stargate"),
        (
            "libs/job_grammar.py",
            "restart_owed: mcp, stargate",
        ),
        (
            "libs/job_vocab/__init__.py",
            "restart_owed: git_integration_worker, mcp, stargate",
        ),
        (
            "libs/prompt_expand_consume/__init__.py",
            "restart_owed: git_integration_worker, stargate",
        ),
        ("libs/stargate_chat/__init__.py", "restart_owed: mcp"),
        (
            "libs/work_key_grammar.py",
            "restart_owed: git_integration_worker, mcp",
        ),
    ],
)
def test_restart_owed_import_gap_libs_name_nominated_services(
    path: str, expected: str
) -> None:
    """a:37769: verified runtime importers are the restart set."""
    assert restart_owed_line([path]) == expected


def test_restart_owed_stargate_service_tree_is_stargate_only() -> None:
    """S2 a:37748: a stargate tree edit restarts stargate via path prefix."""
    text = restart_owed_line(
        ["services/universal-stargate/systems/frontier_consult/route.py"]
    )
    assert text == "restart_owed: stargate"


def test_model_manager_test_file_does_not_owe_manage() -> None:
    """A pytest module under scripts/model_manager is not a manage restart.

    manage is not a sync-restart slug. A production module under the same
    prefix still maps to manage.
    """
    assert (
        restart_owed_line(
            ["scripts/model_manager/ui/controller/test_fleet_liveness.py"]
        )
        == "restart_owed: none"
    )
    assert (
        restart_owed_line(["scripts/model_manager/ui/controller/fleet_liveness.py"])
        == "restart_owed: manage"
    )


def test_restart_owed_event_store_lib_is_event_service() -> None:
    """S3: event_service runs python -m event_store; the lib is its job set."""
    text = restart_owed_line(["libs/event_store/query_client.py"])
    assert text == "restart_owed: event_service"


def test_restart_owed_event_service_ignores_unrelated_docs() -> None:
    text = restart_owed_line(
        [
            "services/event-service/routes/query.py",
            "docs/architecture/overview.md",
        ]
    )
    assert text.splitlines()[0] == "restart_owed: event_service"
    assert "stargate" not in text
    assert "mcp" not in text
    assert "unmapped:" not in text


def test_restart_owed_docs_only_is_none() -> None:
    assert restart_owed_line(["docs/guide.md", "README.md"]) == "restart_owed: none"


def test_restart_owed_charter_runner_script_is_unmapped() -> None:
    """An archived charter-runner script is not a fleet restart slug.

    Dropping the path would hide it. The line reports it unmapped.
    """
    path = "archive/charter_runner/propagation_execute.py"
    text = restart_owed_line([path])
    assert text.startswith("restart_owed: none\n")
    assert f"unmapped: {path}" in text


def test_restart_owed_unmapped_service_path_is_reported() -> None:
    text = restart_owed_line(["services/not-a-fleet-service/app.py"])
    assert text.startswith("restart_owed: none\n")
    assert "unmapped: services/not-a-fleet-service/app.py" in text


def test_materialized_packet_carries_no_restart_line(tmp_path: Path) -> None:
    mp = materialize_conductor(
        "todo:layer-conductor-unify",
        cortex=_StubCortex(),
        out_dir=tmp_path / "packets",
        files_root=tmp_path / "cortex",
    )
    assert NO_RESTART_LINE in mp.text
    assert G7_RESTART_OWED_RULE in mp.text
    assert "restart_owed_for_range" in mp.text
    assert "Do not assemble a path list" in mp.text
    assert "slug_for_service_path / path_prefix" not in mp.text
    assert "missing_shas" in mp.text
    assert "Every nested implement and land prompt" in mp.text
    assert _OLD_NO_RESTART_BAN_FRAGMENT not in mp.text
    assert "non-forced sync_restart" in G7_RESTART_OWED_RULE
    rematerialized = materialize_conductor(
        "todo:layer-conductor-unify",
        cortex=_StubCortex(),
        out_dir=tmp_path / "packets-hop",
        files_root=tmp_path / "cortex-hop",
        rematerialize=RematerializeContext(hop_seq=2, predecessor_dispatch_id="pred-1"),
    )
    assert NO_RESTART_LINE in rematerialized.text


def test_conductor_preamble_repeats_no_restart_line() -> None:
    text = resolve_prompt_preamble(
        handoff_contract="conductor",
        prompt_preamble=None,
        inferred_contract=None,
        lane="B",
        dispatch_id="cond-hop",
        has_packet_path=True,
        thread_id="14965",
        hop_seq=2,
        hop_from="pred-1",
    )
    assert NO_RESTART_LINE in text
    assert G7_RESTART_OWED_RULE in text
    assert "restart_owed_for_range" in text
    assert "Do not assemble a path list" in text
    assert "missing_shas" in text


def test_skill_nested_dispatch_examples_carry_no_restart_line() -> None:
    for path in _SKILL_REFS:
        body = path.read_text(encoding="utf-8")
        assert NO_RESTART_LINE in body, path.name
    packet = _SKILL_REFS[0].read_text(encoding="utf-8")
    assert "G7 land nest" in packet
    assert "contract=implement" in packet


def test_no_restart_line_narrow_mcp_nocache_exception() -> None:
    """Commissioned no-cache MCP rebuild is the sole rebuild escape hatch."""
    assert "scripts/sync-and-restart-mcp.sh" in NO_RESTART_LINE
    assert "--no-cache" in NO_RESTART_LINE
    assert "commission explicitly" in NO_RESTART_LINE
    assert "hub checkout on master" in NO_RESTART_LINE
    assert "not manage drain-gated" in NO_RESTART_LINE
    assert "sync_in_progress" in NO_RESTART_LINE
    assert NO_RESTART_LINE.count("scripts/sync-and-restart-mcp.sh") == 1
    assert "Never manage stop, start, rebuild, propagate, or force" in NO_RESTART_LINE
    assert "never force=true" in NO_RESTART_LINE
    assert "restart_intent_id" in NO_RESTART_LINE


def test_tier_c_lane_b_leaf_preamble_narrowed_restart_rule() -> None:
    """Fails on pre-2026-12-05 absolute no-restart injection (a:37762 narrowing)."""
    text = resolve_prompt_preamble(
        handoff_contract="implement",
        prompt_preamble=None,
        inferred_contract="implement",
        lane="B",
        lane_worktree="/tmp/lane-worktree",
        delegation_tier="C",
        existing_text="commission body",
    )
    assert NO_RESTART_LINE in text
    assert _OLD_NO_RESTART_BAN_FRAGMENT not in text
    assert "parent/conductor restarts" not in text
    assert "non-forced" in text
    assert "landed its own change on hub master" in text
    assert "The operator seat restarts the named slugs" not in G7_RESTART_OWED_RULE
    assert "Never manage stop, start, rebuild, propagate, or force" in text
    assert "restart_intent_id" in NO_RESTART_LINE
    assert "wait_healthy in-turn" in NO_RESTART_LINE
