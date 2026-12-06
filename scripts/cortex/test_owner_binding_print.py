"""S-2: the registry CLIs print ``owner_binding_id=`` once, right after ``cdp_url=``.

Only a launch that minted custody returns a binding, so a ``--no-launch``
register (binding ``None``) must print exactly what it printed before.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from claude_bundles.cdp_registry.custody_write import CustodyJob
from claude_bundles.cdp_registry.models import _row_to_registration

pytestmark = pytest.mark.offline

_BINDING = "0123456789abcdef0123456789abcdef"


def _registration(binding: str | None) -> Any:
    base = _row_to_registration(
        {
            "registration_id": "rid-print",
            "port": 19100,
            "profile_suffix": "reg-print",
            "profile": "/tmp/claude-ai-chrome-profile-reg-print",
            "holder": "print-test",
            "purpose": "ask",
        }
    )
    assert base.owner_binding_id is None
    return dataclasses.replace(base, owner_binding_id=binding)


def _assert_binding_follows_cdp_url(out: str) -> None:
    lines = out.splitlines()
    owner_lines = [line for line in lines if line.startswith("owner_binding_id=")]
    assert owner_lines == [f"owner_binding_id={_BINDING}"]
    url_index = next(i for i, line in enumerate(lines) if line.startswith("cdp_url="))
    assert lines[url_index + 1] == owner_lines[0]


def _recording(calls: list[dict[str, Any]], binding: str | None):
    def _fake(*args: Any, **kwargs: Any) -> Any:
        calls.append({"args": args, **kwargs})
        return _registration(binding)

    return _fake


def _assert_cli_job(call: dict[str, Any]) -> None:
    job = call["job"]
    assert isinstance(job, CustodyJob) and job.job_authority == "registry_cli"


def test_cli_prints_owner_binding_after_cdp_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.cortex import (
        cdp_registry_cli,
        cowork_project_ask,
        purge_unpinned_chats,
    )

    # cdp_registry_cli register: with a binding, then --no-launch without one.
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cdp_registry_cli.cdp_registry, "register_lane", _recording(calls, _BINDING)
    )
    cdp_registry_cli.main(["register", "--holder", "print-test"])
    _assert_binding_follows_cdp_url(capsys.readouterr().out)
    _assert_cli_job(calls[-1])

    monkeypatch.setattr(
        cdp_registry_cli.cdp_registry, "register_lane", _recording(calls, None)
    )
    cdp_registry_cli.main(["register", "--holder", "print-test", "--no-launch"])
    no_launch_out = capsys.readouterr().out
    assert no_launch_out.splitlines()[:4] == [
        "registration_id=rid-print",
        "cdp_url=http://127.0.0.1:19100",
        "port=19100",
        "profile_suffix=reg-print",
    ]
    assert "owner_binding_id" not in no_launch_out
    assert calls[-1]["launch"] is False

    # cowork_project_ask: the shared printer.
    cowork_project_ask._print_registration(_registration(_BINDING))
    _assert_binding_follows_cdp_url(capsys.readouterr().out)
    cowork_project_ask._print_registration(_registration(None))
    assert "owner_binding_id" not in capsys.readouterr().out

    # purge_unpinned_chats: the register and the reattach branches.
    async def _no_purge(*_args: Any, **_kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(purge_unpinned_chats, "run", _no_purge)
    monkeypatch.setattr(
        purge_unpinned_chats.cdp_registry, "deregister_lane", lambda *_a, **_k: None
    )
    for argv, name in (
        ([], "register_lane"),
        (["--registration-id", "rid-print"], "reattach"),
    ):
        monkeypatch.setattr(
            purge_unpinned_chats.cdp_registry, name, _recording(calls, _BINDING)
        )
        assert purge_unpinned_chats.main(argv) == 0
        _assert_binding_follows_cdp_url(capsys.readouterr().out)
        _assert_cli_job(calls[-1])
