"""Site-neutral chat harvest models and URL classifier."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

from continuity_tape.messages import messages_sha256 as _messages_sha256
from pydantic import BaseModel, Field

Site = Literal["grok", "claude"]
UrlKind = Literal["conversation", "claude_code_project"]
TurnAuthor = Literal["user", "assistant"]
TurnSource = Literal["archive", "dom"]
IncludeTurns = Literal["none", "last", "range"]
HarvestOutcome = Literal[
    "harvested",
    "streaming",
    "no_conversation",
    "unauthenticated",
    "no_tab",
    "archive_conflict",
    "unreachable",
    "refused",
]
PasteGrant = Literal["explicit", "operator"]


class ChatTurn(BaseModel):
    author: TurnAuthor
    ordinal: int
    text: str
    source: TurnSource


class ConflictDetail(BaseModel):
    """Conflict at a 1-based message position in the persisted envelope."""

    ordinal: int
    existing_digest: str
    new_digest: str
    existing_len: int
    new_len: int
    existing_snippet: str
    new_snippet: str


class ChatHarvestRequest(BaseModel):
    url: str
    site: Site | None = None
    metadata_only: bool = False
    include_turns: IncludeTurns = "none"
    limit: int = Field(10, ge=1, le=50)
    after_turn: int | None = None
    supersede: bool = False
    cdp_url: str | None = None


class ChatHarvestResponse(BaseModel):
    outcome: HarvestOutcome
    site: str | None = None
    conversation_id: str | None = None
    url: str | None = None
    archive_uri: str | None = None
    archive_sha256: str | None = None
    harvested_at: str | None = None
    turn_count: int = 0
    message_count: int = 0
    messages_sha256: str | None = None
    last_turn_index: int | None = None
    alignment: str | None = None
    streaming: bool = False
    truncated: bool = False
    tab_present: bool | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)
    existing_sha256: str | None = None
    conflict: ConflictDetail | None = None
    code: str | None = None
    reason: str | None = None
    opened_on_demand: bool = False
    binding: dict[str, Any] | None = None

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        data = super().model_dump(*args, **kwargs)
        # An unreachable dial did not observe a conversation. Default zeros
        # would read as an empty transcript.
        identity_only = (
            self.binding is not None and self.turn_count == 0 and not self.messages
        )
        if self.outcome == "unreachable" or identity_only:
            for key in (
                "turn_count",
                "message_count",
                "messages",
                "streaming",
                "truncated",
            ):
                data.pop(key, None)
        return data


class ChatPasteRequest(BaseModel):
    url: str
    site: Site | None = None
    prompt_text: str | None = None
    prompt_uri: str | None = None
    prompt_path: str | None = None
    grant: PasteGrant
    cdp_url: str | None = None
    wait_reply: bool = False


class ChatPasteResponse(BaseModel):
    ok: bool
    site: str | None = None
    conversation_id: str | None = None
    url: str | None = None
    archive_uri: str | None = None
    archive_sha256: str | None = None
    send_verified: bool = False
    pasted_at: str | None = None
    code: str | None = None
    reason: str | None = None


class ClassifyOk(BaseModel):
    ok: Literal[True] = True
    site: Site
    conversation_id: str
    url: str
    url_kind: UrlKind
    project_id: str | None = None
    thread_id: str | None = None


class ClassifyRefuse(BaseModel):
    ok: Literal[False] = False
    code: str
    reason: str


ClassifyResult = ClassifyOk | ClassifyRefuse

DEFAULT_RELAY_STATE_FILE = Path("/tmp/grok-claude-relay.state.json")
RELAY_LOCK_MAX_AGE_S = 120.0


def relay_lock_fresh(
    state_file: Path = DEFAULT_RELAY_STATE_FILE,
    *,
    max_age_s: float = RELAY_LOCK_MAX_AGE_S,
) -> bool:
    """True when the grok-claude relay lockfile was updated within *max_age_s*."""
    import json
    import time

    if not state_file.is_file():
        return False
    try:
        payload = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    updated_at = payload.get("updated_at")
    if updated_at is None:
        return False
    if isinstance(updated_at, int | float):
        age = time.time() - float(updated_at)
    else:
        from datetime import UTC, datetime

        try:
            parsed = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
            age = (datetime.now(UTC) - parsed.astimezone(UTC)).total_seconds()
        except ValueError:
            return False
    return 0 <= age < max_age_s


def project_messages_view(
    messages: list[dict[str, Any]],
    *,
    include_turns: IncludeTurns = "none",
    limit: int = 10,
    after_turn: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return a view slice of *messages* for inline response projection."""
    if include_turns == "none":
        return [], False
    pool = messages
    if after_turn is not None:
        pool = [m for m in messages if int(m.get("turn_index") or 0) > after_turn]
    if include_turns == "last" and pool:
        pool = [pool[-1]]
    truncated = len(pool) > limit
    view = [dict(m) for m in pool[:limit]]
    return view, truncated


def _turn_count_from_messages(messages: list[dict[str, Any]]) -> int:
    if not messages:
        return 0
    return max(int(m.get("turn_index") or 0) for m in messages)


def build_harvest_response(
    *,
    site: str,
    live_id: str,
    live_url: str,
    messages: list[dict[str, Any]],
    streaming: bool,
    include_turns: IncludeTurns = "none",
    limit: int = 10,
    after_turn: int | None = None,
    harvested_at: str | None = None,
    archive_uri: str | None = None,
    archive_sha256: str | None = None,
    alignment: str | None = None,
    opened_on_demand: bool = False,
) -> ChatHarvestResponse:
    view, truncated = project_messages_view(
        messages, include_turns=include_turns, limit=limit, after_turn=after_turn
    )
    msg_sha = _messages_sha256(messages) if messages else None
    turn_count = _turn_count_from_messages(messages)
    return ChatHarvestResponse(
        outcome="streaming" if streaming else "harvested",
        site=site,
        conversation_id=live_id,
        url=live_url,
        archive_uri=archive_uri,
        archive_sha256=archive_sha256,
        harvested_at=harvested_at,
        turn_count=turn_count,
        message_count=len(messages),
        messages_sha256=msg_sha,
        last_turn_index=turn_count if turn_count else None,
        alignment=alignment,
        streaming=streaming,
        truncated=truncated,
        messages=view,
        opened_on_demand=opened_on_demand,
    )


def claude_code_project_key(url: str) -> tuple[str, str | None] | None:
    """Return (project_id, thread_id) when *url* is a classified claude_code_project URL."""
    result = classify_chat_url(url)
    if isinstance(result, ClassifyOk) and result.url_kind == "claude_code_project":
        if result.project_id is None:
            return None
        return (result.project_id, result.thread_id)
    return None


def _normalize_host(host: str) -> str:
    host = (host or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def classify_chat_url(
    url: str,
    *,
    site: Site | None = None,
) -> ClassifyResult:
    """Classify a product-chat URL into site + conversation_id or refuse."""
    if not (url or "").strip():
        return ClassifyRefuse(code="url_required", reason="url is required")

    parsed = urlparse(url.strip())
    host = _normalize_host(parsed.hostname or "")
    path = parsed.path or "/"
    path_lower = path.lower()
    url_kind: UrlKind = "conversation"
    project_id: str | None = None
    thread_id: str | None = None
    canonical_url: str | None = None

    if host == "grok.com":
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "c" and parts[1]:
            inferred_site: Site = "grok"
            conversation_id = parts[1]
        elif path in ("", "/"):
            inferred_site = "grok"
            conversation_id = ""
        else:
            return ClassifyRefuse(
                code="unknown_grok_path",
                reason=f"unsupported grok.com path: {path!r}",
            )
    elif host == "claude.ai":
        if "/cowork/cse_" in path_lower:
            return ClassifyRefuse(
                code="use_cse_session",
                reason="Cowork CSE URLs must use cse_session, not chat_session",
            )
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "chat" and parts[1]:
            inferred_site = "claude"
            conversation_id = parts[1]
        elif parts and parts[0] == "code":
            if len(parts) == 1 or path_lower in ("/code", "/code/"):
                inferred_site = "claude"
                conversation_id = ""
            elif len(parts) >= 2 and parts[1] == "project":
                if len(parts) != 3 or not re.fullmatch(
                    r"chan_[A-Za-z0-9_-]+", parts[2]
                ):
                    return ClassifyRefuse(
                        code="invalid_claude_code_project_path",
                        reason=f"invalid claude.ai/code/project path: {path!r}",
                    )
                project_id = parts[2]
                thread_vals = parse_qs(parsed.query, keep_blank_values=True).get(
                    "thread"
                )
                if thread_vals is None:
                    thread_id = None
                elif len(thread_vals) == 1 and re.fullmatch(
                    r"cmsg_[A-Za-z0-9_-]+", thread_vals[0]
                ):
                    thread_id = thread_vals[0]
                else:
                    return ClassifyRefuse(
                        code="invalid_claude_code_project_path",
                        reason=f"invalid claude.ai/code/project thread query: {path!r}",
                    )
                inferred_site = "claude"
                url_kind = "claude_code_project"
                conversation_id = (
                    project_id if thread_id is None else f"{project_id}/{thread_id}"
                )
                canonical_url = f"https://claude.ai/code/project/{project_id}"
                if thread_id is not None:
                    canonical_url = f"{canonical_url}?thread={thread_id}"
            elif len(parts) >= 2 and parts[1].startswith("session_"):
                inferred_site = "claude"
                conversation_id = parts[1].removeprefix("session_")
            elif len(parts) >= 3 and parts[1] == "session" and parts[2]:
                inferred_site = "claude"
                conversation_id = parts[2]
            else:
                return ClassifyRefuse(
                    code="unknown_claude_path",
                    reason=f"unsupported claude.ai/code path: {path!r}",
                )
        elif parts == ["new"] or path_lower in ("/new", "/new/"):
            inferred_site = "claude"
            conversation_id = ""
        else:
            return ClassifyRefuse(
                code="unknown_claude_path",
                reason=f"unsupported claude.ai path: {path!r}",
            )
    else:
        return ClassifyRefuse(
            code="unsupported_site",
            reason=f"unsupported host: {host!r}",
        )

    if site is not None and site != inferred_site:
        return ClassifyRefuse(
            code="site_mismatch",
            reason=f"explicit site={site!r} does not match host ({inferred_site!r})",
        )

    return ClassifyOk(
        site=inferred_site,
        conversation_id=conversation_id,
        url=canonical_url or url.strip(),
        url_kind=url_kind,
        project_id=project_id,
        thread_id=thread_id,
    )
