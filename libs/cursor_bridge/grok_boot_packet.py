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

PIN_CORE_SHA = "10ce69dc13d5c848e1fc20f563bf04edef2123dd008abd313bd97d7bffe56752"
PIN_DESIGN_SHA = "4b09a82cda5740001155fc0888a2902fef03a602c52a296493efddcdf6202885"
PIN_BOOT_SHA = "f5e4bbb3b65eb78b1af7ffd8e36fdd4a928ed2952fee30ecadd672d70a8afc20"
PIN_TEMPLATES_SHA = "842926fbe280514f72672c7a996ca8d888a9badb3c71daa36362e7231e629029"
PIN_SKILLS_SHA = "237d6abb9c2caba833c830fbd2a4f24658e40fb0a6d6e2390355ad9fcb3b6a5a"
SKILLS_DIGEST_FIXTURE = (
    "67f3309b8989ecaddb92dc7be60adb505db6458e030463b95fad830b1f47f35c"
)

_RE_CORE_S4 = re.compile(
    r'§\s*4\b.*workflow|"The workflow"',
    re.IGNORECASE | re.DOTALL,
)
_RE_CORE_S9 = re.compile(
    r'§\s*9\b.*[Rr]ecords|"Records and reports"',
    re.IGNORECASE | re.DOTALL,
)
_RE_CORE_S10 = re.compile(r"§\s*10\b.*[Hh]ops", re.IGNORECASE | re.DOTALL)
_RE_DESIGN_DO = re.compile(r"Do this", re.IGNORECASE)
_RE_DESIGN_ITEM10 = re.compile(
    r"item\s*10\b.*[Ll]and each increment",
    re.IGNORECASE | re.DOTALL,
)
_RE_BOOT_57 = re.compile(
    r"5\.7\b|Hop@contextUsagePercent|Lean window hop",
    re.IGNORECASE,
)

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
    r"^4c\.\s+READINESS CITE:|" + re.escape(URI_READINESS_PREFIX),
    re.MULTILINE | re.IGNORECASE,
)
_ROUTE_WORK = re.compile(r"^5\.\s*WORK:", re.MULTILINE | re.IGNORECASE)

_RE_4A_HEADING = re.compile(r"4a\.|FIRST LOOK", re.IGNORECASE)
_RE_COMPUTER_CHECK_HEADING = re.compile(r"COMPUTER CHECK|4c\.", re.IGNORECASE)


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
    """True when ``text`` matches the large-body pointer steer shape."""
    needle = "Full commission text ("
    if needle not in (text or ""):
        return False
    line = (text or "").strip()
    if not line.startswith(needle):
        return False
    return "is at cortex://" in line or "is at workspaces://" in line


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
    if URI_CORE not in body:
        return False, "first_look_incomplete"
    if URI_DESIGN not in body:
        return False, "first_look_incomplete"
    if URI_BOOT not in body:
        return False, "first_look_incomplete"
    if not _RE_CORE_S4.search(body):
        return False, "first_look_incomplete"
    if not _RE_CORE_S9.search(body):
        return False, "first_look_incomplete"
    if not _RE_CORE_S10.search(body):
        return False, "first_look_incomplete"
    if not _RE_DESIGN_DO.search(body):
        return False, "first_look_incomplete"
    if not _RE_DESIGN_ITEM10.search(body):
        return False, "first_look_incomplete"
    if not _RE_BOOT_57.search(body):
        return False, "first_look_incomplete"
    return True, None


def _readiness_block_ok(body: str) -> bool:
    if re.search(r"^4c\.\s+READINESS CITE:", body, re.MULTILINE | re.IGNORECASE):
        return True
    if re.search(
        rf"^4c\.\s+.*{re.escape(URI_READINESS_PREFIX)}",
        body,
        re.MULTILINE | re.IGNORECASE,
    ):
        return True
    m = re.search(r"^4c\.\s+COMPUTER CHECK", body, re.MULTILINE | re.IGNORECASE)
    if not m:
        m = _RE_COMPUTER_CHECK_HEADING.search(body)
    if not m:
        return False
    line_end = body.find("\n", m.start())
    first_line = body[m.start() : (line_end if line_end >= 0 else len(body))]
    if ":" in first_line:
        tail = first_line.split(":", 1)[1].strip()
        if len(tail) >= 20:
            return True
    if line_end >= 0:
        continuation: list[str] = []
        for line in body[line_end + 1 :].splitlines():
            if re.match(r"^5\.\s", line):
                break
            if line.strip():
                continuation.append(line)
        return bool("\n".join(continuation).strip())
    return False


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
    }


__all__ = [
    "PIN_BOOT_SHA",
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
