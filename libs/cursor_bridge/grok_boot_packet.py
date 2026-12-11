"""Grok Bot startup packet assemble, validate, readiness, and First Look receipt helpers."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# First Look pin URIs (substring markers; hashes are documentation pins, not validators).
URI_CORE = "cortex://notes/system/grand-impresario/core.md"
URI_DESIGN = "cortex://notes/system/design/design-philosophy.md"
URI_BOOT = "cortex://notes/system/runbooks/grok-bot-boot.md"
URI_READINESS_PREFIX = "cortex://notes/tmp/grok-bot/readiness/"
URI_FIRST_LOOK_PREFIX = "cortex://notes/tmp/grok-bot/first-look/"

PIN_CORE_SHA = "8f7c919ea574e8fb588e0077bb0942454716fcdb57e2cd5eed395edf0335dd19"
PIN_DESIGN_SHA = "4b09a82cda5740001155fc0888a2902fef03a602c52a296493efddcdf6202885"
RECEIPT_BOOT_SHA = "e79cffe065a8a35912111b90a10ec15408271c5e00a93973d8a78833f51070aa"
PIN_BOOT_SHA = "e79cffe065a8a35912111b90a10ec15408271c5e00a93973d8a78833f51070aa"
PIN_TEMPLATES_SHA = "cea52a37e89a04b2437c9e3207e171bc28f08b2e38ca8f0ea2ad962dac3d9e84"
PIN_SKILLS_SHA = "38d7084dbebb7288292363e28d45937ed1db1324a9f2f67186fd645220883637"
PIN_TEMPLATES_ARCHIVE_SHA = "f4b8187bd3343052a6b950b47795c2c60844d9c51a75dbce7385d2237694648f"
PIN_BOOT_ARCHIVE_SHA = "1e8c50bc112f3a2ca53be766220f2c25bb0667240212167e46ab338b8477c756"
SKILLS_DIGEST_FIXTURE = (
    "d4262299ad8a4e28253369ed770120bfa6e5e3be94210294ab10db9da93ca0f4"
)

_RE_CORE_S4 = re.compile(r'§\s*4\b.*workflow|"The workflow"', re.IGNORECASE)
_RE_CORE_S9 = re.compile(r'§\s*9\b.*[Rr]ecords|"Records and reports"', re.IGNORECASE)
_RE_CORE_S10 = re.compile(r"§\s*10\b.*[Hh]ops", re.IGNORECASE)
_RE_DESIGN_DO = re.compile(r"Do this", re.IGNORECASE)
_RE_DESIGN_ITEM10 = re.compile(r"item\s*10\b.*[Ll]and each increment", re.IGNORECASE)
_RE_BOOT_57 = re.compile(
    r"§\s*5\.7\b|Hop@contextUsagePercent|Lean window",
    re.IGNORECASE,
)
_RE_POINTER_LINE = re.compile(
    r"^Full commission text \(\d+ bytes\) is at (?:cortex|workspaces)://",
    re.MULTILINE,
)
_RE_NEXT_PACKET_HEADING = re.compile(r"^\d+[a-z]?\.\s", re.MULTILINE | re.IGNORECASE)

_RE_OUTCOME = re.compile(r"^\s*[-*]\s*outcome:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
_RE_BOOT_SHA = re.compile(
    r"boot:.*?read_sha256\s+([0-9a-f]{64})",
    re.IGNORECASE | re.DOTALL,
)
_RE_SKILLS_DIGEST = re.compile(
    r"skills digest\s*=\s*.*?=\s*([0-9a-f]{64})",
    re.IGNORECASE | re.DOTALL,
)

_STALE_CITE_CLAUSE = (
    "If stale per boot §1.1 and run §1.1 "
    "(receipt boot sha ≠ booted boot sha ∨ skills digest ≠ current skills ∨ outcome ≠ pass), "
    "re-run §1.1 before work."
)

_ROUTE_4A = re.compile(r"^4a\.\s", re.MULTILINE | re.IGNORECASE)
_ROUTE_4B = re.compile(r"^4b\.\s", re.MULTILINE | re.IGNORECASE)
_ROUTE_4C = re.compile(r"^4c\.\s", re.MULTILINE | re.IGNORECASE)
_ROUTE_READINESS_CITE = re.compile(
    r"^4c\.\s+(?:READINESS CITE:|.*" + re.escape(URI_READINESS_PREFIX) + r")",
    re.MULTILINE | re.IGNORECASE,
)
_ROUTE_WORK = re.compile(r"^5\.\s*WORK:", re.MULTILINE | re.IGNORECASE)

class PacketError(Exception):
    """Validation or assemble failure with a stable code."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


def _err(code: str, reason: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "reason": reason}


def _ok(**extra: Any) -> dict[str, Any]:
    return {"ok": True, **extra}


def is_commission_pointer_text(text: str) -> bool:
    """True when any line matches the large-body pointer steer shape."""
    return _RE_POINTER_LINE.search(text or "") is not None


def _section_between(body: str, start_heading: str, end_heading: str) -> str | None:
    """Slice packet body from ``start_heading`` line through line before ``end_heading``."""
    m_start = re.search(
        rf"^{re.escape(start_heading)}\s",
        body,
        re.MULTILINE | re.IGNORECASE,
    )
    m_end = re.search(
        rf"^{re.escape(end_heading)}\s",
        body,
        re.MULTILINE | re.IGNORECASE,
    )
    if not m_start or not m_end or m_end.start() <= m_start.start():
        return None
    return body[m_start.start() : m_end.start()]


def _section_from_heading(body: str, heading_prefix: str) -> str | None:
    """Slice from ``heading_prefix`` through the line before the next packet heading."""
    m = re.search(rf"^{re.escape(heading_prefix)}\s", body, re.MULTILINE | re.IGNORECASE)
    if not m:
        return None
    rest = body[m.start() :]
    m_next = _RE_NEXT_PACKET_HEADING.search(rest, pos=1)
    if m_next:
        return rest[: m_next.start()]
    return rest


def _lines_containing(block: str, uri: str) -> str:
    return "\n".join(line for line in block.splitlines() if uri in line)


def skills_digest(skill_bodies: Mapping[str, str]) -> str:
    """SHA-256 of sorted id/body pairs (YAML frontmatter stripped, bodies stripped)."""
    parts: list[str] = []
    for skill_id in sorted(skill_bodies):
        body = _strip_yaml_frontmatter(skill_bodies[skill_id]).strip()
        parts.append(f"{skill_id}\n{body}")
    payload = "\n".join(parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_skill_bodies_from_rebuild_markdown(text: str) -> dict[str, str]:
    """Parse ``grok-bot-boot-skills.md`` rebuild source into id → body."""
    out: dict[str, str] = {}
    chunks = re.split(r"\n##\s+", text)
    for chunk in chunks[1:]:
        first_nl = chunk.find("\n")
        if first_nl < 0:
            continue
        skill_id = chunk[:first_nl].strip()
        rest = chunk[first_nl + 1 :]
        m = re.search(r"````markdown\n(.*?)````", rest, re.DOTALL)
        if not m:
            m = re.search(r"```markdown\n(.*?)```", rest, re.DOTALL)
        if m:
            out[skill_id] = m.group(1)
    return out


def _strip_yaml_frontmatter(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end >= 0:
            return text[end + 4 :]
    return text


def parse_receipt(text: str) -> dict[str, Any]:
    """Parse a host readiness receipt (boot §1.1 layout)."""
    outcome_m = _RE_OUTCOME.search(text or "")
    boot_m = _RE_BOOT_SHA.search(text or "")
    digest_m = _RE_SKILLS_DIGEST.search(text or "")
    return {
        "outcome": (outcome_m.group(1).strip().lower() if outcome_m else None),
        "boot_sha256": boot_m.group(1) if boot_m else None,
        "skills_digest": digest_m.group(1) if digest_m else None,
        "raw": text,
    }


def stale_receipt(
    parsed: Mapping[str, Any],
    *,
    boot_sha256: str,
    skills_digest_hex: str,
) -> tuple[bool, list[str]]:
    """Return (is_stale, reasons) vs current boot sha and skills digest."""
    reasons: list[str] = []
    if (parsed.get("outcome") or "").lower() != "pass":
        reasons.append("outcome_not_pass")
    if parsed.get("boot_sha256") != boot_sha256:
        reasons.append("boot_sha_mismatch")
    if parsed.get("skills_digest") != skills_digest_hex:
        reasons.append("skills_digest_mismatch")
    return (bool(reasons), reasons)


def _first_look_markers_ok(body: str) -> tuple[bool, str | None]:
    block = _section_between(body, "4a.", "4b.")
    if not block:
        return False, "first_look_incomplete"
    core_blob = _lines_containing(block, URI_CORE)
    if not core_blob:
        return False, "first_look_incomplete"
    if not _RE_CORE_S4.search(core_blob):
        return False, "first_look_incomplete"
    if not _RE_CORE_S9.search(core_blob):
        return False, "first_look_incomplete"
    if not _RE_CORE_S10.search(core_blob):
        return False, "first_look_incomplete"
    design_blob = _lines_containing(block, URI_DESIGN)
    if not design_blob or not _RE_DESIGN_DO.search(design_blob):
        return False, "first_look_incomplete"
    if not _RE_DESIGN_ITEM10.search(design_blob):
        return False, "first_look_incomplete"
    boot_blob = _lines_containing(block, URI_BOOT)
    if not boot_blob or not _RE_BOOT_57.search(boot_blob):
        return False, "first_look_incomplete"
    return True, None


def _readiness_block_ok(body: str) -> bool:
    block = _section_from_heading(body, "4c.")
    if not block:
        return False
    if re.search(r"^4c\.\s+READINESS CITE:", block, re.MULTILINE | re.IGNORECASE):
        return True
    if re.search(
        rf"^4c\.\s+.*{re.escape(URI_READINESS_PREFIX)}",
        block,
        re.MULTILINE | re.IGNORECASE,
    ):
        return True
    lines = block.splitlines()
    if not lines:
        return False
    first = lines[0]
    if not re.match(r"^4c\.\s+COMPUTER CHECK", first, re.IGNORECASE):
        return False
    body_parts: list[str] = []
    if ":" in first:
        tail = first.split(":", 1)[1].strip()
        if tail:
            body_parts.append(tail)
    for line in lines[1:]:
        if _RE_NEXT_PACKET_HEADING.match(line):
            break
        if line.strip():
            body_parts.append(line)
    return len(" ".join(body_parts).strip()) >= 20


def probe_startup_packet_route(body: str) -> bool:
    """Hermetic route check: 4a → 4b → (4c|cite) → WORK."""
    text = body or ""
    i4a = _search_first(_ROUTE_4A, text)
    i4b = _search_first(_ROUTE_4B, text)
    i4c = _search_first(_ROUTE_4C, text)
    icite = _search_first(_ROUTE_READINESS_CITE, text)
    iwork = _search_first(_ROUTE_WORK, text)
    if i4a < 0 or i4b < 0 or iwork < 0:
        return False
    mid_candidates = [i for i in (i4c, icite) if i >= 0]
    if not mid_candidates:
        return False
    mid = min(mid_candidates)
    return i4a < i4b < mid < iwork


def _search_first(pattern: re.Pattern[str], text: str) -> int:
    m = pattern.search(text)
    return m.start() if m else -1


def validate_startup_packet(body: str) -> dict[str, Any]:
    """Validate a startup or commission packet body (markers + route + readiness)."""
    text = (body or "").strip()
    if not text:
        return _err("startup_packet_invalid", "empty body")
    ok_fl, code = _first_look_markers_ok(text)
    if not ok_fl:
        return _err(code or "first_look_incomplete", "First Look pins or section markers missing")
    if not re.search(r"^4b\.\s", text, re.MULTILINE | re.IGNORECASE):
        return _err("startup_packet_invalid", "mailbox block (4b) missing")
    if not _readiness_block_ok(text):
        return _err("readiness_block_missing", "need non-empty COMPUTER CHECK or readiness cite")
    if not probe_startup_packet_route(text):
        return _err("startup_packet_invalid", "route order must be 4a→4b→(4c|cite)→WORK")
    if not _ROUTE_WORK.search(text):
        return _err("startup_packet_invalid", "WORK block missing")
    return _ok()


def _render_work_line(work_fields: Mapping[str, Any]) -> str:
    wk = str(work_fields.get("work_key") or "").strip()
    ask = str(work_fields.get("ask") or "").strip()
    acceptance = str(work_fields.get("acceptance") or "").strip()
    arch = str(work_fields.get("arch_context") or "").strip()
    if not wk or not ask or not acceptance:
        raise PacketError("missing_work_fields", "work_key, ask, and acceptance required")
    line = f"5. WORK: work_key={wk}; ask={ask}; acceptance={acceptance}"
    if arch:
        line += f"; arch_context={arch}"
    return line


def _cite_block(uri: str, sha: str | None) -> str:
    u = uri.strip()
    sha_s = f" @{sha}" if (sha or "").strip() else ""
    return (
        f"4c. READINESS CITE: {u}{sha_s}\n"
        f"    Later seat on this computer — skip §1.1 run when receipt is current. {_STALE_CITE_CLAUSE}"
    )


def assemble_startup_packet(
    *,
    template_text: str,
    first_seat: bool,
    readiness_receipt_uri: str | None = None,
    readiness_receipt_sha: str | None = None,
    work_fields: Mapping[str, Any],
) -> str:
    """Build a startup packet from caller-supplied template text (no env/cortex reads)."""
    tpl = (template_text or "").strip()
    if not tpl:
        raise PacketError("missing_template_text", "template_text required")
    if not first_seat and not (readiness_receipt_uri or "").strip():
        raise PacketError("cite_requires_uri", "readiness_receipt_uri required when first_seat=false")
    work_line = _render_work_line(work_fields)
    lines = tpl.splitlines()
    out_lines: list[str] = []
    skipped_4c = False
    for line in lines:
        if re.match(r"^5\.\s*WORK:", line, re.IGNORECASE):
            out_lines.append(work_line)
            continue
        if not first_seat and re.match(r"^4c\.|^4c\s", line, re.IGNORECASE):
            skipped_4c = True
            continue
        if not first_seat and "COMPUTER CHECK" in line.upper() and "4c" in line.lower():
            skipped_4c = True
            continue
        out_lines.append(line)
    body = "\n".join(out_lines)
    if not first_seat:
        cite = _cite_block(str(readiness_receipt_uri or ""), readiness_receipt_sha)
        if re.search(r"^4b\.\s", body, re.MULTILINE | re.IGNORECASE):
            body = re.sub(
                r"(4b\.[^\n]*\n(?:.*\n)*?)(?=^5\.|\Z)",
                lambda m: m.group(1) + cite + "\n",
                body,
                count=1,
                flags=re.MULTILINE | re.DOTALL,
            )
        else:
            body = body + "\n" + cite
    elif not skipped_4c and "COMPUTER CHECK" not in body.upper():
        raise PacketError(
            "first_seat_requires_4c_inputs",
            "template missing 4c COMPUTER CHECK for first seat",
        )
    return body.strip() + "\n"


@dataclass
class FirstLookReceipt:
    agent_id: str
    pins: list[dict[str, str]]
    readiness: str
    utc_timestamp: str


def render_first_look_receipt(
    *,
    agent_id: str,
    pins: list[dict[str, str]],
    readiness: str,
    utc_timestamp: str | None = None,
) -> str:
    """Render First Look evidence receipt (N4 carrier)."""
    ts = utc_timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [
        f"# Grok Bot First Look receipt — {agent_id.strip()}",
        "",
        f"- agent_id: {agent_id.strip()}",
        f"- utc_timestamp: {ts}",
        "- pins:",
    ]
    for row in pins:
        lines.append(f"  - uri: {row['uri']}")
        lines.append(f"    read_sha256: {row['read_sha256']}")
    lines.append(f"- readiness: {readiness.strip()}")
    return "\n".join(lines) + "\n"


def parse_first_look_receipt(text: str) -> FirstLookReceipt:
    """Parse a First Look receipt written by :func:`render_first_look_receipt`."""
    agent_m = re.search(r"^-\s*agent_id:\s*(.+)$", text, re.MULTILINE)
    ts_m = re.search(r"^-\s*utc_timestamp:\s*(.+)$", text, re.MULTILINE)
    readiness_m = re.search(r"^-\s*readiness:\s*(.+)$", text, re.MULTILINE)
    pins: list[dict[str, str]] = []
    for uri_m, sha_m in zip(
        re.finditer(r"^\s+-\s*uri:\s*(.+)$", text, re.MULTILINE),
        re.finditer(r"^\s+read_sha256:\s*(.+)$", text, re.MULTILINE),
        strict=False,
    ):
        pins.append({"uri": uri_m.group(1).strip(), "read_sha256": sha_m.group(1).strip()})
    if not agent_m or not ts_m or not readiness_m:
        raise PacketError("startup_packet_invalid", "first look receipt parse failed")
    return FirstLookReceipt(
        agent_id=agent_m.group(1).strip(),
        pins=pins,
        readiness=readiness_m.group(1).strip(),
        utc_timestamp=ts_m.group(1).strip(),
    )


def startup_packet_pin_catalog() -> dict[str, str]:
    """Documented pin shas for boot §6 and template refresh (AC5)."""
    return {
        "core": PIN_CORE_SHA,
        "design_philosophy": PIN_DESIGN_SHA,
        "boot": PIN_BOOT_SHA,
        "templates": PIN_TEMPLATES_SHA,
        "skills": PIN_SKILLS_SHA,
        "boot_archive": PIN_BOOT_ARCHIVE_SHA,
        "templates_archive": PIN_TEMPLATES_ARCHIVE_SHA,
    }


__all__ = [
    "PIN_BOOT_ARCHIVE_SHA",
    "PIN_BOOT_SHA",
    "RECEIPT_BOOT_SHA",
    "PIN_TEMPLATES_ARCHIVE_SHA",
    "PIN_CORE_SHA",
    "PIN_DESIGN_SHA",
    "PIN_SKILLS_SHA",
    "PIN_TEMPLATES_SHA",
    "SKILLS_DIGEST_FIXTURE",
    "URI_BOOT",
    "URI_CORE",
    "URI_DESIGN",
    "URI_FIRST_LOOK_PREFIX",
    "URI_READINESS_PREFIX",
    "FirstLookReceipt",
    "PacketError",
    "assemble_startup_packet",
    "is_commission_pointer_text",
    "parse_first_look_receipt",
    "parse_receipt",
    "parse_skill_bodies_from_rebuild_markdown",
    "probe_startup_packet_route",
    "render_first_look_receipt",
    "skills_digest",
    "stale_receipt",
    "startup_packet_pin_catalog",
    "validate_startup_packet",
]
