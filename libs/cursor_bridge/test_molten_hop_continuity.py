"""Regression: hop mailbox rebind before CONTINUITY (offline)."""

from __future__ import annotations

from cursor_bridge.molten_hop_continuity import (
    after_hop_successor,
    build_hop_continuity_brief,
    continuity_brief_delivery_needle,
    rebind_hop_mailbox_subscription,
    send_hop_continuity_via_wake_tab,
    user_turn_matches_continuity_brief,
)

POINTER = "cortex://tmp/cursor-transcripts/current_d38c5d35-612b-49fd-a233-e52790f37d31.json"


def test_rebind_hop_mailbox_subscription_dry_run_payload() -> None:
    out = rebind_hop_mailbox_subscription(
        mailbox="25759",
        successor_id="97de7fae-1202-4a53-beea-9d58d82f5502",
        gui_host="orion-node",
        title="25759 export-shell-write hop",
        predecessor_id="142c8b63-50e9-48f9-8205-3ed3b0236ca8",
        dry_run=True,
    )
    assert out["ok"] is True
    assert out["path"] == "/endpoint-subscriptions"
    payload = out["payload"]
    assert payload["agent"] == "cursor"
    assert payload["thread_scope"] == "25759"
    assert payload["agent_id"] == "97de7fae-1202-4a53-beea-9d58d82f5502"
    assert payload["display"] == "orion-node"
    assert payload["bound_by"] == "desk-hop"
    assert "142c8b63" in str(payload.get("evidence") or "")
    assert "AGENT_BUS_DB_PATH" not in str(out)


def test_after_hop_successor_rebinds_before_continuity(monkeypatch) -> None:
    calls: list[str] = []

    def _fake_rebind(**kwargs):  # type: ignore[no-untyped-def]
        calls.append("rebind")
        assert kwargs["mailbox"] == "25759"
        assert kwargs["successor_id"] == "97de7fae-1202-4a53-beea-9d58d82f5502"
        return {"ok": True, "op": "subscribe", "subscription_id": 22842}

    def _fake_wake(**kwargs):  # type: ignore[no-untyped-def]
        calls.append("continuity")
        assert kwargs["agent_id"] == "97de7fae-1202-4a53-beea-9d58d82f5502"
        assert kwargs.get("thread") is None
        assert "Mailbox: 25759." in kwargs["brief"]
        return {"ok": True, "op": "wake_tab", "continuity": True}

    monkeypatch.setattr(
        "cursor_bridge.molten_hop_continuity.rebind_hop_mailbox_subscription",
        _fake_rebind,
    )
    monkeypatch.setattr(
        "cursor_bridge.molten_hop_continuity.send_hop_continuity_via_wake_tab",
        _fake_wake,
    )
    brief = build_hop_continuity_brief(
        predecessor_id="142c8b63-50e9-48f9-8205-3ed3b0236ca8",
        mailbox="25759",
        export_uri=POINTER,
    )
    out = after_hop_successor(
        successor_id="97de7fae-1202-4a53-beea-9d58d82f5502",
        gui_host="orion-node",
        continuity_brief=brief,
        send_continuity=True,
        mailbox="25759",
        title="25759 export-shell-write hop",
        predecessor_id="142c8b63-50e9-48f9-8205-3ed3b0236ca8",
    )
    assert out["ok"] is True
    assert calls == ["rebind", "continuity"]
    assert out["mailbox_rebind"]["subscription_id"] == 22842


def test_continuity_brief_delivery_needle() -> None:
    brief = build_hop_continuity_brief(
        predecessor_id="b48377cd-506e-48ff-b61a-bef2dd1e30f9",
        mailbox="25759",
        export_uri=POINTER,
    )
    needle = continuity_brief_delivery_needle(brief)
    assert needle["predecessor_id"] == "b48377cd-506e-48ff-b61a-bef2dd1e30f9"
    assert needle["mailbox"] == "25759"
    assert user_turn_matches_continuity_brief(
        brief, predecessor_id=needle["predecessor_id"], mailbox=needle["mailbox"]
    )


def test_send_hop_continuity_skips_when_brief_already_visible(monkeypatch) -> None:
    brief = build_hop_continuity_brief(
        predecessor_id="b48377cd-506e-48ff-b61a-bef2dd1e30f9",
        mailbox="25759",
        export_uri=POINTER,
    )

    def _fake_probe(**_kwargs):  # type: ignore[no-untyped-def]
        return {"present": True, "check_ok": True, "source": "molten.conversation.open"}

    def _fake_relay(**_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("relay_wake_tab must not run when brief is already present")

    monkeypatch.setattr(
        "cursor_bridge.molten_hop_continuity.successor_already_has_continuity_brief",
        _fake_probe,
    )
    monkeypatch.setattr(
        "cursor_bridge.bridge_glass_relay.relay_wake_tab",
        _fake_relay,
    )
    out = send_hop_continuity_via_wake_tab(
        gui_host="orion-node",
        agent_id="fe98c837-ddae-4c9c-887f-dd02cf0c94bc",
        brief=brief,
    )
    assert out["ok"] is True
    assert out.get("skipped") is True
    assert out.get("reason") == "continuity_already_present"


def test_send_hop_continuity_delivers_when_probe_misses(monkeypatch) -> None:
    brief = build_hop_continuity_brief(
        predecessor_id="b48377cd-506e-48ff-b61a-bef2dd1e30f9",
        mailbox="25759",
    )
    relay_calls: list[dict] = []

    def _fake_probe(**_kwargs):  # type: ignore[no-untyped-def]
        return {"present": False, "check_ok": True}

    def _fake_relay(**kwargs):  # type: ignore[no-untyped-def]
        relay_calls.append(kwargs)
        return {"ok": True, "delivered": True}

    monkeypatch.setattr(
        "cursor_bridge.molten_hop_continuity.successor_already_has_continuity_brief",
        _fake_probe,
    )
    monkeypatch.setattr(
        "cursor_bridge.bridge_glass_relay.relay_wake_tab",
        _fake_relay,
    )
    out = send_hop_continuity_via_wake_tab(
        gui_host="orion-node",
        agent_id="fe98c837-ddae-4c9c-887f-dd02cf0c94bc",
        brief=brief,
    )
    assert out["ok"] is True
    assert relay_calls and relay_calls[0]["body"] == brief
    assert out.get("skipped") is not True


def test_molten_hop_cli_wires_rebind_after_successor(monkeypatch) -> None:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "molten-hop.py"
    spec = importlib.util.spec_from_file_location("molten_hop_cli", path)
    assert spec is not None and spec.loader is not None
    molten_hop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(molten_hop)

    order: list[str] = []

    def _fake_submit(*_a, **_kwargs):  # type: ignore[no-untyped-def]
        order.append("submit")
        return {
            "ok": True,
            "session_id": "97de7fae-1202-4a53-beea-9d58d82f5502",
            "sessionId": "97de7fae-1202-4a53-beea-9d58d82f5502",
        }

    def _fake_after(**kwargs):  # type: ignore[no-untyped-def]
        order.append("after")
        assert kwargs["successor_id"] == "97de7fae-1202-4a53-beea-9d58d82f5502"
        assert kwargs["mailbox"] == "25759"
        assert kwargs["send_continuity"] is True
        assert "Mailbox: 25759." in str(kwargs.get("continuity_brief") or "")
        return {"ok": True, "mailbox_rebind": {"ok": True}, "continuity": {"ok": True}}

    monkeypatch.setattr(molten_hop, "submit_hop_handoff", _fake_submit)
    monkeypatch.setattr(molten_hop, "after_hop_successor", _fake_after)
    rc = molten_hop.main(
        [
            "--export-uri",
            POINTER,
            "--predecessor-id",
            "142c8b63-50e9-48f9-8205-3ed3b0236ca8",
            "--mailbox",
            "25759",
            "--dry-run",
        ]
    )
    assert rc == 0
    assert order == ["submit", "after"]
