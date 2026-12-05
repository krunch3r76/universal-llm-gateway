"""Sync sqlite sources for web-tab status list mode."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable


class ListBudgetExceeded(Exception):  # noqa: N818
    """Thread-phase sqlite budget exceeded (progress handler interrupt)."""


def enumerate_house_agent_tab_index_pairs(
    *,
    agent: str | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[tuple[str, str]]:
    """Distinct ``(house_id, agent)`` from wake ledger and subscription heads.

    Applies ``agent`` in SQL when truthy (D11). ``deadline`` uses a sqlite progress
    handler ([universal:obs-over-timeouts]: blocking sqlite inside a bounded step).
    """
    try:
        from agent_bus_store.db.connection import _db_path, connect
    except ImportError:
        return []
    if not os.path.isfile(_db_path()):
        return []
    ledger_filtered = (
        "SELECT thread_id, agent, MAX(id) AS newest "
        "FROM endpoint_wake_ledger "
        "WHERE trim(coalesce(thread_id, '')) != '' "
        "AND trim(coalesce(agent, '')) != '' "
        "AND agent = ? "
        "GROUP BY thread_id, agent "
        "ORDER BY newest DESC"
    )
    ledger_unfiltered = (
        "SELECT thread_id, agent, MAX(id) AS newest "
        "FROM endpoint_wake_ledger "
        "WHERE trim(coalesce(thread_id, '')) != '' "
        "AND trim(coalesce(agent, '')) != '' "
        "GROUP BY thread_id, agent "
        "ORDER BY newest DESC"
    )
    sub_filtered = (
        "SELECT s.id, s.agent, s.thread_scope, s.home_house_id "
        "FROM agent_endpoint_subscriptions AS s "
        "WHERE s.id IN ("
        "  SELECT MAX(id) FROM agent_endpoint_subscriptions "
        "  WHERE agent = ? "
        "  GROUP BY agent, thread_scope"
        ") "
        "ORDER BY s.id DESC"
    )
    sub_unfiltered = (
        "SELECT s.id, s.agent, s.thread_scope, s.home_house_id "
        "FROM agent_endpoint_subscriptions AS s "
        "WHERE s.id IN ("
        "  SELECT MAX(id) FROM agent_endpoint_subscriptions "
        "  GROUP BY agent, thread_scope"
        ") "
        "ORDER BY s.id DESC"
    )
    pairs_out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _append(house_id: str, agent_name: str) -> None:
        key = (house_id, agent_name)
        if key in seen:
            return
        seen.add(key)
        pairs_out.append(key)

    try:
        with connect() as conn:
            if deadline is not None:
                conn.set_progress_handler(lambda: 1 if clock() > deadline else 0, 1000)
            try:
                if agent:
                    ledger_params: tuple[str, ...] = (agent.strip(),)
                    ledger_sql = ledger_filtered
                    sub_sql = sub_filtered
                    sub_params: tuple[str, ...] = (agent.strip(),)
                else:
                    ledger_params = ()
                    ledger_sql = ledger_unfiltered
                    sub_sql = sub_unfiltered
                    sub_params = ()

                for row in conn.execute(ledger_sql, ledger_params):
                    house = str(row["thread_id"]).strip()
                    ag = str(row["agent"]).strip()
                    if not ag:
                        continue
                    _append(house, ag)

                sub_rows = conn.execute(sub_sql, sub_params).fetchall()
                for row in sub_rows:
                    ag = str(row["agent"] or "").strip()
                    if not ag:
                        continue
                    scope = str(row["thread_scope"] or "").strip()
                    if scope and scope not in {"*", "main-wake"}:
                        _append(scope, ag)
                    home = row["home_house_id"]
                    if isinstance(home, str) and home.strip():
                        _append(home.strip(), ag)
            finally:
                conn.set_progress_handler(None, 0)
    except sqlite3.OperationalError as exc:
        if deadline is not None and clock() > deadline:
            raise ListBudgetExceeded from exc
        return []
    except (sqlite3.Error, OSError):
        return []
    return pairs_out


def _read_agent_scope_binding(house_id: str, agent: str) -> dict:
    try:
        from agent_bus_store.db.endpoint_wake_ledger import (
            _cursor_glass_actuation,
            _orion_chat_actuation_from_row,
            resolve_subscription_for_thread,
        )
        from web_chat_relay.orion_wake import holder_conversation_url

        from web_tab.conversation_id import conversation_id_from_url
    except ImportError:
        return {
            "binding_state": None,
            "url": None,
            "conversation_id": None,
            "binding_row_id": None,
            "cdp_url": None,
        }
    resolved = resolve_subscription_for_thread(agent, house_id)
    if resolved is None:
        return {
            "binding_state": "unbound",
            "url": None,
            "conversation_id": None,
            "binding_row_id": None,
            "cdp_url": None,
        }
    _route, row = resolved
    row_id = row.get("id")
    if str(row.get("state") or "") != "subscribed":
        return {
            "binding_state": "unbound",
            "url": None,
            "conversation_id": None,
            "binding_row_id": row_id,
            "cdp_url": None,
        }
    actuation = _orion_chat_actuation_from_row(row) or _cursor_glass_actuation(row)
    url: str | None = None
    conv: str | None = None
    cdp_url: str | None = None
    if isinstance(actuation, dict):
        raw_url = actuation.get("conversation_url")
        url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None
        raw_cid = actuation.get("conversation_id")
        conv = raw_cid.strip() if isinstance(raw_cid, str) and raw_cid.strip() else None
        raw_cdp = actuation.get("cdp_url")
        cdp_url = (
            raw_cdp.strip() if isinstance(raw_cdp, str) and raw_cdp.strip() else None
        )
        if conv is None and url:
            conv = conversation_id_from_url(url)
    if not url:
        holder = holder_conversation_url(row)
        url = holder.strip() if isinstance(holder, str) and holder.strip() else None
        if url and conv is None:
            conv = conversation_id_from_url(url)
    return {
        "binding_state": "bound",
        "url": url,
        "conversation_id": conv,
        "binding_row_id": row_id,
        "cdp_url": cdp_url,
    }


def _wake_ledger_snapshots(
    house_id: str, agent: str
) -> tuple[dict | None, dict | None]:
    try:
        from agent_bus_store.db.connection import _db_path, connect
    except ImportError:
        return None, None
    if not os.path.isfile(_db_path()):
        return None, None
    try:
        with connect() as conn:
            delivered = conn.execute(
                "SELECT id, wake_id, state, reason, created_at FROM endpoint_wake_ledger "
                "WHERE thread_id=? AND agent=? AND state='delivered' "
                "ORDER BY id DESC LIMIT 1",
                (house_id, agent),
            ).fetchone()
            non_delivered = conn.execute(
                "SELECT id, wake_id, state, reason, created_at FROM endpoint_wake_ledger "
                "WHERE thread_id=? AND agent=? AND state!='delivered' "
                "ORDER BY id DESC LIMIT 1",
                (house_id, agent),
            ).fetchone()
    except (sqlite3.Error, OSError):
        return None, None
    return (
        dict(delivered) if delivered is not None else None,
        dict(non_delivered) if non_delivered is not None else None,
    )
