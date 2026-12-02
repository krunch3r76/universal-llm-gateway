"""Unit tests for mailbox 25759 retrieval-report intake gate."""

from __future__ import annotations

from pathlib import Path

import pytest
from tools._frontier_mailbox_25759_retrieval import require_mailbox_25759_retrieval_report

pytestmark = pytest.mark.offline

_EXAMPLE_URI = "cortex://notes/tmp/packets/example-retrieval-report.md"
_CITED_PROMPT = f"retrieval_report: {_EXAMPLE_URI}\nbrief\n"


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
        require_mailbox_25759_retrieval_report(
            **_kwargs(prompt=_CITED_PROMPT)
        )
        is None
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
        require_mailbox_25759_retrieval_report(
            **_kwargs(dispatch_thread_id="25760")
        )
        is None
    )


def test_non_generate_noop() -> None:
    assert (
        require_mailbox_25759_retrieval_report(
            **_kwargs(op="handoff")
        )
        is None
    )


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
        require_mailbox_25759_retrieval_report(
            **_kwargs(prompt=None, sidecar_ref=uri)
        )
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