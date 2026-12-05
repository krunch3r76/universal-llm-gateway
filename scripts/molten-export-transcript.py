#!/usr/bin/env python3
"""Export a Molten session transcript to cortex://tmp/cursor-transcripts/ via shell write.

Default is CDP ``conversation.transcript`` (full session markdown) via
``libs/cursor_bridge/molten_transcript_export`` → JSON under CORTEX_FILES_ROOT
(torus mcp-data bind). Export is user/assistant dialogue only (``### Tool``
sections and ``BRIDGE_WAKE`` harness lines stripped in the library). Pass
``--explorer-fallback`` only to open the GUI Save As picker when the shell path
cannot fetch rows.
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

from cursor_bridge.cortex_transcript_temp import (  # noqa: E402
    normalize_mailbox_id,
    read_transcript_export,
)
from cursor_bridge.molten_transcript_export import (  # noqa: E402
    DEFAULT_MAX_DIALOGUE_MESSAGES,
    export_molten_transcript,
    redact_export_result_for_cli,
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("session_id", help="Molten Agents session UUID")
    p.add_argument(
        "--gui-host",
        default="orion-node",
        help="Glass/Molten CDP host label (default: orion-node)",
    )
    p.add_argument(
        "-o",
        "--out",
        type=Path,
        help=(
            "Override output path. Hop default without -o: "
            "{mailbox}-{unix_ts}-current_<id>.json under cortex tmp/"
        ),
    )
    p.add_argument(
        "--mailbox",
        default="",
        help=(
            "House/mailbox thread id for hop write naming "
            "({mailbox}-{unix_ts}-current_<session>.json). "
            "Digits only, 1–18 chars. Required for hop exports."
        ),
    )
    p.add_argument(
        "--explorer-fallback",
        action="store_true",
        help="If CDP row fetch fails, open the GUI Save As picker (not default)",
    )
    p.add_argument(
        "--timeout-s",
        type=float,
        default=20.0,
        help="CDP await timeout seconds (default: 20)",
    )
    p.add_argument(
        "--verify",
        action="store_true",
        help="After export, read back the file and check messages_sha256",
    )
    p.add_argument(
        "--max-messages",
        type=int,
        default=DEFAULT_MAX_DIALOGUE_MESSAGES,
        help=(
            "Max dialogue messages to keep (newest retained; oldest dropped). "
            f"Default {DEFAULT_MAX_DIALOGUE_MESSAGES}. Pass 0 for uncapped."
        ),
    )
    args = p.parse_args(argv)
    # Prefer shared cortex bind so MCP fs(cortex://) sees the file.
    os.environ.setdefault("CORTEX_FILES_ROOT", "/mnt/torus/mcp-data/files")
    mailbox: str | None = None
    mb_raw = (args.mailbox or "").strip()
    if mb_raw:
        try:
            mailbox = normalize_mailbox_id(mb_raw)
        except ValueError:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "reason": "mailbox_invalid",
                        "path_kind": "shell_write",
                    },
                    indent=2,
                )
            )
            return 1
    max_messages = int(args.max_messages)
    result = export_molten_transcript(
        args.session_id.strip(),
        gui_host=args.gui_host,
        out_path=args.out,
        allow_explorer_fallback=bool(args.explorer_fallback),
        timeout_s=float(args.timeout_s),
        max_messages=(None if max_messages <= 0 else max_messages),
        mailbox=mailbox,
    )
    if args.verify and result.get("ok"):
        sid = str(result.get("session_id") or args.session_id.strip())
        verify_path = args.out
        if verify_path is None and result.get("path"):
            verify_path = Path(str(result["path"]))
        check = read_transcript_export(sid, out_path=verify_path)
        result["verify"] = {k: v for k, v in check.items() if k != "payload"}
        if not check.get("ok"):
            result["ok"] = False
            result["reason"] = check.get("reason", "verify_failed")
    print(json.dumps(redact_export_result_for_cli(result), indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
