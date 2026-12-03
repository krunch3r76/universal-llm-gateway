"""REST projection of hop transcript exports under ``tmp/cursor-transcripts``."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel
from universal_logging import get_logger

from cursor_bridge.cortex_transcript_temp import normalize_mailbox_id
from cursor_bridge.hop_exports import (
    HopExport,
    HopExportMailboxError,
    HopExportsDirMissingError,
    HopExportTieError,
    latest_hop_export,
    list_hop_exports,
)

router = APIRouter(prefix="/hop-exports", tags=["hop-exports"])
_logger = get_logger("cortex-api.hop-exports")

_LIST_DESC = (
    "Hop exports for a mailbox derived from filenames only; bodies are not read. "
    "Use ``/hop-exports/latest`` before acting on the newest export."
)
_LATEST_DESC = (
    "Newest hop export for a mailbox (filename order, then ``meta.mailbox`` check). "
    "Use this before acting on the newest export."
)


class HopExportRow(BaseModel):
    """One listed hop export (``path`` is files-root-relative)."""

    path: str
    uri: str
    mailbox: str
    ts: int
    session: str


class HopExportList(BaseModel):
    ok: bool = True
    mailbox: str
    exports: list[HopExportRow]


class HopExportLatest(BaseModel):
    ok: bool = True
    mailbox: str
    export: HopExportRow


def _api_detail(
    *,
    code: str,
    message: str,
    data: dict,
    status_code: int,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code,
            "message": message,
            "source": "cortex-api",
            "retryable": False,
            "data": data,
        },
    )


def _value_error_code(exc: ValueError) -> str:
    text = str(exc)
    colon = text.find(":")
    return text[:colon] if colon >= 0 else text


def _row(export: HopExport) -> HopExportRow:
    return HopExportRow(
        path=export.rel,
        uri=export.uri,
        mailbox=export.mailbox,
        ts=export.ts,
        session=export.session,
    )


@router.get("", response_model=HopExportList, description=_LIST_DESC)
def get_hop_exports(
    mailbox: str = Query("", description="Mailbox / house thread id (digits only)."),
) -> HopExportList:
    try:
        mb = normalize_mailbox_id(mailbox)
    except ValueError as exc:
        code = _value_error_code(exc)
        raise _api_detail(
            code=code,
            message=str(exc),
            data={},
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        ) from exc
    try:
        rows = list_hop_exports(mb)
    except HopExportsDirMissingError as exc:
        _logger.warning(
            "hop_exports_dir_missing rel=%s",
            exc.rel,
        )
        raise _api_detail(
            code="hop_exports_dir_missing",
            message=str(exc),
            data={
                "mailbox": mb,
                "path": exc.rel,
            },
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc
    return HopExportList(
        mailbox=mb,
        exports=[_row(r) for r in rows],
    )


@router.get("/latest", response_model=HopExportLatest, description=_LATEST_DESC)
def get_latest_hop_export(
    mailbox: str = Query("", description="Mailbox / house thread id (digits only)."),
) -> HopExportLatest:
    try:
        mb = normalize_mailbox_id(mailbox)
    except ValueError as exc:
        code = _value_error_code(exc)
        raise _api_detail(
            code=code,
            message=str(exc),
            data={},
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        ) from exc
    try:
        export = latest_hop_export(mb)
    except HopExportsDirMissingError as exc:
        _logger.warning(
            "hop_exports_dir_missing rel=%s",
            exc.rel,
        )
        raise _api_detail(
            code="hop_exports_dir_missing",
            message=str(exc),
            data={
                "mailbox": mb,
                "path": exc.rel,
            },
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc
    except HopExportTieError as exc:
        raise _api_detail(
            code="hop_exports_latest_tie",
            message=str(exc),
            data={
                "mailbox": mb,
                "ts": exc.ts,
                "sessions": list(exc.sessions),
            },
            status_code=status.HTTP_409_CONFLICT,
        ) from exc
    except HopExportMailboxError as exc:
        raise _api_detail(
            code="hop_exports_latest_mailbox_mismatch",
            message=str(exc),
            data={
                "mailbox": mb,
                "reason": exc.reason,
                "found": exc.found,
                "path": exc.export.rel,
                "uri": exc.export.uri,
            },
            status_code=status.HTTP_409_CONFLICT,
        ) from exc
    if export is None:
        raise _api_detail(
            code="hop_exports_none",
            message="no hop exports for mailbox",
            data={"mailbox": mb},
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return HopExportLatest(mailbox=export.mailbox, export=_row(export))