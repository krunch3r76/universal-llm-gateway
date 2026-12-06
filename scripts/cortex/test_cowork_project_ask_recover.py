"""P-R CLI explicit-ID branches (W3c): R6 selector R12.

``cowork_project_ask`` and ``purge_unpinned_chats`` must hand ``reattach`` the
caller's ``owner_binding_id`` and a ``registry_cli`` job, and hand
``register_lane`` a ``registry_cli`` job. ``reattach`` and ``register_lane``
are replaced by autospecs of the real functions, so a call that leaves out the
required ``job`` raises ``TypeError`` exactly as the real one would.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest
from claude_bundles.cdp_registry import lifecycle
from claude_bundles.cdp_registry.custody import RegistrationPaused
from claude_bundles.cdp_registry.custody_write import CustodyJob
from claude_bundles.cdp_registry.models import _row_to_registration

pytestmark = pytest.mark.offline


def _registration() -> Any:
    return _row_to_registration(
        {
            "registration_id": "R",
            "port": 19100,
            "profile_suffix": "reg-recover",
            "profile": "/tmp/claude-ai-chrome-profile-reg-recover",
            "holder": "recover-test",
            "purpose": "ask",
        }
    )


def _assert_registry_cli_job(kwargs: dict[str, Any], where: str) -> None:
    job = kwargs["job"]
    assert isinstance(job, CustodyJob), f"{where}: job is {job!r}"
    assert job.job_authority == "registry_cli", f"{where}: {job.job_authority!r}"
    assert isinstance(job.job_id, str) and job.job_id, where


@pytest.fixture
def clis(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Both CLIs with their work stubbed out and the registry calls autospecced."""
    from scripts.cortex import cowork_project_ask, purge_unpinned_chats

    async def _no_purge(*_args: Any, **_kwargs: Any) -> int:
        return 0

    monkeypatch.delenv("CDP_OWNER_BINDING_ID", raising=False)
    monkeypatch.delenv("CDP_HOLDER", raising=False)
    monkeypatch.setattr(cowork_project_ask, "_dispatch", lambda *_a, **_k: 0)
    monkeypatch.setattr(purge_unpinned_chats, "run", _no_purge)
    registry = cowork_project_ask.cdp_registry
    assert purge_unpinned_chats.cdp_registry is registry
    monkeypatch.setattr(registry, "deregister_lane", lambda *_a, **_k: None)
    reattach = create_autospec(lifecycle.reattach, return_value=_registration())
    register = create_autospec(lifecycle.register_lane, return_value=_registration())
    monkeypatch.setattr(registry, "reattach", reattach)
    monkeypatch.setattr(registry, "register_lane", register)
    return {
        "cowork_project_ask": cowork_project_ask,
        "purge_unpinned_chats": purge_unpinned_chats,
        "reattach": reattach,
        "register_lane": register,
    }


def test_cli_branches_forward_binding_and_registry_cli_job(
    clis: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reattach, register = clis["reattach"], clis["register_lane"]
    for name in ("cowork_project_ask", "purge_unpinned_chats"):
        main = clis[name].main

        # (a) explicit ID with the flag
        reattach.reset_mock()
        assert main(["--registration-id", "R", "--owner-binding-id", "ob-1"]) == 0
        assert reattach.call_count == 1 and register.call_count == 0, name
        call = reattach.call_args
        assert call.args == ("R",), f"{name} (a)"
        assert call.kwargs.get("owner_binding_id") == "ob-1", f"{name} (a)"
        _assert_registry_cli_job(call.kwargs, f"{name} (a) reattach")

        # (a') explicit ID, no flag: the binding comes from the environment
        reattach.reset_mock()
        with monkeypatch.context() as scoped:
            scoped.setenv("CDP_OWNER_BINDING_ID", "ob-env")
            assert main(["--registration-id", "R"]) == 0
        call = reattach.call_args
        assert call.kwargs.get("owner_binding_id") == "ob-env", f"{name} (a')"
        _assert_registry_cli_job(call.kwargs, f"{name} (a') reattach")

        # no flag and no environment: no binding is invented
        reattach.reset_mock()
        assert main(["--registration-id", "R"]) == 0
        assert reattach.call_args.kwargs.get("owner_binding_id") is None, name

        # (b) no ID: a fresh registration owned by this CLI
        reattach.reset_mock()
        register.reset_mock()
        assert main([]) == 0
        assert register.call_count == 1 and reattach.call_count == 0, name
        _assert_registry_cli_job(register.call_args.kwargs, f"{name} (b) register_lane")
        register.reset_mock()
    capsys.readouterr()


def test_cli_pause_raises_before_print_and_abort_handlers(
    clis: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    armed: list[Any] = []
    monkeypatch.setattr(
        clis["cowork_project_ask"],
        "install_abort_handlers",
        lambda *args, **_kwargs: armed.append(args),
    )
    clis["reattach"].side_effect = RegistrationPaused(
        registration_id="R", reason="custody_owned"
    )
    for name in ("cowork_project_ask", "purge_unpinned_chats"):
        with pytest.raises(RegistrationPaused):
            clis[name].main(
                ["--registration-id", "R", "--owner-binding-id", "ob-2"]
                + (["--deregister-on-exit"] if name == "cowork_project_ask" else [])
            )
        out = capsys.readouterr().out
        assert "registration_id=" not in out and "cdp_url=" not in out, name
    assert armed == []
