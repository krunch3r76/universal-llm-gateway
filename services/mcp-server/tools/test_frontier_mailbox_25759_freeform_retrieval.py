"""Unit tests for mailbox 25759 retrieval + cursor-sdk lifecycle preflight."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools._frontier_mailbox_25759_retrieval import (
    require_mailbox_25759_retrieval_report,
)

pytestmark = pytest.mark.offline

_EXAMPLE_URI = "cortex://notes/tmp/packets/example-retrieval-report.md"
_CITED_PROMPT = f"retrieval_report: {_EXAMPLE_URI}\nbrief\n"
_RUNG_PROMPT = f"retrieval_report: {_EXAMPLE_URI}\nlean_ladder_rung: densify\nbrief\n"


def _kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "op": "generate",
        "dispatch_thread_id": "25759",
        "contract": "freeform",
        "prompt": "dispatch without citation",
    }
    base.update(overrides)
    return base


def test_refuses_freeform_without_retrieval_report() -> None:
    err = require_mailbox_25759_retrieval_report(**_kwargs())  # type: ignore[arg-type]
    assert err is not None
    assert err["error"]["code"] == "mailbox_25759_retrieval_report_required"
    assert err["field"] == "retrieval_report"


def test_admits_when_prompt_carries_citation() -> None:
    assert (
        require_mailbox_25759_retrieval_report(**_kwargs(prompt=_CITED_PROMPT)) is None
    )


@pytest.mark.parametrize("contract", ["confer", "code-review", "conductor", "wrap"])
def test_refuses_non_implement_contracts(contract: str) -> None:
    err = require_mailbox_25759_retrieval_report(**_kwargs(contract=contract))  # type: ignore[arg-type]
    assert err is not None
    assert err["error"]["code"] == "mailbox_25759_retrieval_report_required"


def test_implement_exempt_without_citation() -> None:
    assert (
        require_mailbox_25759_retrieval_report(
            **_kwargs(contract="implement", prompt=None)
        )
        is None
    )


def test_other_mailbox_noop() -> None:
    assert (
        require_mailbox_25759_retrieval_report(**_kwargs(dispatch_thread_id="25760"))
        is None
    )


def test_non_generate_noop() -> None:
    assert require_mailbox_25759_retrieval_report(**_kwargs(op="handoff")) is None


def test_generation_options_retrieval_report_counts() -> None:
    assert (
        require_mailbox_25759_retrieval_report(
            **_kwargs(
                prompt=None,
                generation_options={"retrieval_report": _EXAMPLE_URI},
            )
        )
        is None
    )


def test_sidecar_cortex_body_with_citation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "notes" / "sidecar.md"
    report.parent.mkdir(parents=True)
    report.write_text(_CITED_PROMPT, encoding="utf-8")
    monkeypatch.setattr(
        "implement_admission.closeout_helpers.cortex_files_root", lambda: tmp_path
    )
    uri = "cortex://notes/sidecar.md"
    assert (
        require_mailbox_25759_retrieval_report(**_kwargs(prompt=None, sidecar_ref=uri))
        is None
    )


def test_missing_cortex_sidecar_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "implement_admission.closeout_helpers.cortex_files_root", lambda: tmp_path
    )
    err = require_mailbox_25759_retrieval_report(
        **_kwargs(
            prompt=None,
            sidecar_ref="cortex://notes/missing-sidecar.md",
        )
    )  # type: ignore[arg-type]
    assert err is not None
    assert err["error"]["code"] == "mailbox_25759_retrieval_report_required"


def test_repo_relative_packet_path_skipped_without_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "implement_admission.closeout_helpers.cortex_files_root", lambda: tmp_path
    )
    err = require_mailbox_25759_retrieval_report(
        **_kwargs(prompt=None, packet_path="tmp/packets/local.md")
    )  # type: ignore[arg-type]
    assert err is not None
    assert err["error"]["code"] == "mailbox_25759_retrieval_report_required"


def test_cursor_sdk_refuses_without_todo_work_key() -> None:
    err = require_mailbox_25759_retrieval_report(
        **_kwargs(
            prompt=_RUNG_PROMPT,
            seat="cursor-sdk",
            work_key=None,
            todo_exists=lambda _eid: True,
        )
    )  # type: ignore[arg-type]
    assert err is not None
    assert err["error"]["code"] == "mailbox_25759_todo_required"
    assert err["field"] == "work_key"


def test_cursor_sdk_refuses_missing_todo_entity() -> None:
    err = require_mailbox_25759_retrieval_report(
        **_kwargs(
            prompt=_RUNG_PROMPT,
            seat="cursor-sdk",
            work_key="todo:pass-two-retrieval-sketch",
            density_triage="judgment_required",
            todo_exists=lambda _eid: False,
        )
    )  # type: ignore[arg-type]
    assert err is not None
    assert err["error"]["code"] == "mailbox_25759_todo_required"


def test_cursor_sdk_refuses_without_lifecycle_rung() -> None:
    err = require_mailbox_25759_retrieval_report(
        **_kwargs(
            prompt=_CITED_PROMPT,
            seat="cursor-sdk",
            work_key="todo:pass-two-retrieval-sketch",
            density_triage=None,
            todo_exists=lambda _eid: True,
        )
    )  # type: ignore[arg-type]
    assert err is not None
    assert err["error"]["code"] == "mailbox_25759_lifecycle_rung_required"


def test_cursor_sdk_admits_with_todo_rung_and_report() -> None:
    assert (
        require_mailbox_25759_retrieval_report(
            **_kwargs(
                prompt=_RUNG_PROMPT,
                seat="cursor-sdk",
                work_key="todo:pass-two-retrieval-sketch",
                density_triage="judgment_required",
                todo_exists=lambda eid: eid == "todo:pass-two-retrieval-sketch",
            )
        )
        is None
    )


def test_cursor_sdk_admits_rung_line_without_density_triage() -> None:
    assert (
        require_mailbox_25759_retrieval_report(
            **_kwargs(
                prompt=_RUNG_PROMPT,
                seat="cursor-sdk",
                work_key="todo:pass-two-retrieval-sketch",
                todo_exists=lambda _eid: True,
            )
        )
        is None
    )


def test_non_cursor_sdk_skips_todo_rung_after_retrieval() -> None:
    assert (
        require_mailbox_25759_retrieval_report(
            **_kwargs(prompt=_CITED_PROMPT, seat=None, work_key=None)
        )
        is None
    )
