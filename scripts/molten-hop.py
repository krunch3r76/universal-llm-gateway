#!/usr/bin/env python3
"""Hop a Molten/Cursor Glass seat: export pointer → successor → rebind → CONTINUITY.

Standard hop entrypoint for Orion/:8 Molten. After the successor is minted,
rebinds the mailbox thread_scope to the successor via agent-bus subscribe
(endpoint UDS), then wake_tab a CONTINUITY brief by successor agent id.
Mailbox id stays in the CONTINUITY text. Voice mint on the successor is on
by default when the handoff expression supports it.

Example::

  "$HOME/.venvs/universal/bin/python" scripts/molten-hop.py \\
    --export-uri cortex://tmp/cursor-transcripts/current_<id>.json \\
    --predecessor-id <departing-uuid> \\
    --gui-host orion-node \\
    --title "25759 export-shell-write hop" \\
    --completed "molten-export-transcript cortex temp JSON" \\
    --verified "32 messages; title in meta" \\
    --open-item "script ~435 SLOC over gate" \\
    --mailbox 25759

CONTINUITY ``wake_tab`` is deduped: ``send_hop_continuity_via_wake_tab`` skips a
second ``sendMessage`` when the successor transcript already shows this hop's
CONTINUITY user row (see hop skill § CONTINUITY delivery edge cases).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_LIBS = _REPO / "libs"
if str(_LIBS) not in sys.path:
    sys.path.insert(0, str(_LIBS))

_VENV_ROOT = Path.home() / ".venvs/universal"
_VENV_PYTHON = _VENV_ROOT / "bin/python"
if _VENV_PYTHON.is_file() and Path(sys.prefix).resolve() != _VENV_ROOT.resolve():
    os.execv(str(_VENV_PYTHON), [str(_VENV_PYTHON), *sys.argv])

from cursor_bridge.molten_hop_continuity import (  # noqa: E402
    after_hop_successor,
    build_hop_continuity_brief,
)
from cursor_bridge.molten_hop_handoff import submit_hop_handoff  # noqa: E402


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--export-uri",
        required=True,
        help="cortex://tmp/cursor-transcripts/… URI for the predecessor export",
    )
    p.add_argument("--predecessor-id", default="", help="Departing session UUID")
    p.add_argument("--workspace", default=str(_REPO), help="Workspace folder for createAgent")
    p.add_argument("--gui-host", default="orion-node", help="Glass host (orion-node|:8)")
    p.add_argument("--title", default="", help="Successor sidebar title")
    p.add_argument(
        "--mailbox",
        default="",
        help="Bus mailbox thread_scope: CONTINUITY text + automatic subscribe rebind",
    )
    p.add_argument(
        "--completed",
        action="append",
        default=[],
        help="Completed-work line (repeatable)",
    )
    p.add_argument(
        "--verified",
        action="append",
        default=[],
        help="Verified export/artifact line (repeatable)",
    )
    p.add_argument(
        "--open-item",
        action="append",
        default=[],
        dest="open_items",
        help="Open item / size-gate flag (repeatable)",
    )
    p.add_argument(
        "--no-continuity",
        action="store_true",
        help="Skip CONTINUITY wake_tab (not the default hop protocol)",
    )
    p.add_argument("--timeout-s", type=float, default=60.0)
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    uri = args.export_uri.strip()
    pred = (args.predecessor_id or "").strip() or None
    mailbox = (args.mailbox or "").strip() or None
    handoff = (
        f"Read {uri}. Do not read a compaction segment. "
        "You are the hop successor; a CONTINUITY brief follows via wake_tab."
    )
    brief = build_hop_continuity_brief(
        predecessor_id=pred,
        export_uri=uri,
        completed=args.completed,
        verified=args.verified,
        open_items=args.open_items,
        mailbox=mailbox,
    )
    # Continuity stays in after_hop_successor (post-rebind). submit must not
    # wake before mailbox tip moves to the successor.
    result = submit_hop_handoff(
        handoff,
        workspace=args.workspace,
        gui_host=args.gui_host,
        title=args.title,
        timeout_s=float(args.timeout_s),
        dry_run=bool(args.dry_run),
        mint_voice=True,
        send_continuity=False,
    )
    if result.get("ok"):
        successor = str(
            result.get("sessionId") or result.get("session_id") or ""
        ).strip()
        post = after_hop_successor(
            successor_id=successor,
            gui_host=args.gui_host,
            continuity_brief=brief,
            send_continuity=not args.no_continuity,
            mailbox=mailbox,
            title=args.title,
            predecessor_id=pred,
            dry_run=bool(args.dry_run),
        )
        result["post_successor"] = post
        if not post.get("ok"):
            result["ok"] = False
    # Never print voice client secrets if a full mint blob appears.
    safe = dict(result)
    vm = safe.get("voiceMint")
    if isinstance(vm, dict):
        safe["voiceMint"] = {
            k: ("<redacted>" if "secret" in k.lower() or "token" in k.lower() else v)
            for k, v in vm.items()
        }
    print(json.dumps(safe, indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
