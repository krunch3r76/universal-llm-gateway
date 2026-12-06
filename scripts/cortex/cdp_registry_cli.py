#!/usr/bin/env python3
"""CLI for CDP port registry — register / deregister / list / reclaim."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
if str(_REPO / "libs") not in sys.path:
    sys.path.insert(0, str(_REPO / "libs"))

from claude_bundles import cdp_registry  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_reg = sub.add_parser("register", help="Acquire a fresh (port, profile) lane")
    p_reg.add_argument("--holder", required=True)
    p_reg.add_argument("--purpose", default=None)
    p_reg.add_argument(
        "--mission-kind",
        default=None,
        choices=sorted(cdp_registry.MISSION_KINDS),
        help="Chrome-host lineage: root|hop|side|parallel",
    )
    p_reg.add_argument(
        "--parent-thread",
        default=None,
        help="Bus private-request parent lane (hop/side parent)",
    )
    p_reg.add_argument(
        "--no-launch",
        action="store_true",
        help="Allocate only (no Chrome launch) — tests / dry alloc",
    )

    p_dereg = sub.add_parser("deregister", help="Mark lane released")
    p_dereg.add_argument("--registration-id", required=True)
    p_dereg.add_argument("--kill", action="store_true")

    p_tag = sub.add_parser(
        "set-purpose",
        help="Tag an existing registration with a non-operator registry purpose",
    )
    p_tag.add_argument("--registration-id", required=True)
    p_tag.add_argument(
        "--purpose",
        required=True,
        help="Non-operator tag (currently: houseless)",
    )

    sub.add_parser("list", help="List active registrations")

    p_boot = sub.add_parser(
        "boot-readoption-plan",
        help="Dry-run boot lane re-adoption plan (no registry mutations)",
    )
    p_boot.add_argument(
        "--include-running",
        action="store_true",
        help="Include in-memory running registration_ids from live cdp_ask (default: simulate empty store)",
    )

    p_hygiene = sub.add_parser(
        "hygiene-reclaim",
        help="Reclaim released/orphaned_retry lanes and sweep orphan profiles",
    )
    p_hygiene.add_argument(
        "--yes",
        action="store_true",
        help="Required confirm (destructive to released tombstones)",
    )
    p_hygiene.add_argument(
        "--no-stale-active",
        action="store_true",
        help="Skip stale-active reap (conjunctive TTL+dead PID+port down)",
    )
    p_hygiene.add_argument(
        "--no-orphan-sweep",
        action="store_true",
        help="Skip orphan profile-dir sweep",
    )

    p_retire = sub.add_parser(
        "retire-dormant-binding",
        help="Sanctioned single-row dormant URL binding retire (idempotent)",
    )
    p_retire.add_argument("--registration-id", default=None)
    p_retire.add_argument("--chat-url", default=None)
    p_retire.add_argument(
        "--reason",
        default="sanctioned_dormant_retire",
        help="Audit reason stamped on the journal episode",
    )
    p_retire.add_argument(
        "--caller-agent",
        default=None,
        help="Seat or agent id for audit (caller_agent)",
    )
    p_retire.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve and report without mutating registry or journal",
    )

    args = parser.parse_args(argv)

    if args.cmd == "register":
        reg = cdp_registry.register_lane(
            holder=args.holder,
            purpose=args.purpose,
            mission_kind=args.mission_kind,
            parent_thread=args.parent_thread,
            launch=not args.no_launch,
            job=cdp_registry.CustodyJob.registry_cli(),
        )
        print(f"registration_id={reg.registration_id}")
        print(f"cdp_url={reg.cdp_url}")
        if reg.owner_binding_id is not None:
            print(f"owner_binding_id={reg.owner_binding_id}")
        print(f"port={reg.port}")
        print(f"profile_suffix={reg.profile_suffix}")
        print(f"profile={reg.profile}")
        if reg.display:
            print(f"display={reg.display}")
        if reg.mission_kind:
            print(f"mission_kind={reg.mission_kind}")
        if reg.parent_thread:
            print(f"parent_thread={reg.parent_thread}")
        return 0

    if args.cmd == "deregister":
        cdp_registry.deregister_lane(args.registration_id, kill=args.kill)
        print(f"deregistered registration_id={args.registration_id} kill={args.kill}")
        return 0

    if args.cmd == "set-purpose":
        reg = cdp_registry.set_registration_purpose(
            args.registration_id, args.purpose
        )
        print(f"purpose={reg.purpose} registration_id={reg.registration_id}")
        return 0

    if args.cmd == "list":
        from claude_bundles import cdp_orphans

        print(json.dumps(cdp_orphans.list_surface_payload(), indent=2))
        return 0

    if args.cmd == "boot-readoption-plan":
        from claude_bundles import boot_lane_readoption as blr

        active_rows, live_ports, running_ids, wake_debt = blr.gather_rehearsal_inputs(
            assume_empty_store=not args.include_running,
        )
        plan = blr.plan_boot_lane_readoption(
            active_rows,
            live_ports,
            running_registration_ids=running_ids,
            wake_debt=wake_debt,
        )
        print(json.dumps(blr.plan_as_dict(plan), indent=2))
        return 0

    if args.cmd == "hygiene-reclaim":
        if not args.yes:
            print("pass --yes to reclaim released ports", file=sys.stderr)
            return 2
        result = cdp_registry.hygiene_reclaim_extended(
            include_stale_active=not args.no_stale_active,
            include_orphan_sweep=not args.no_orphan_sweep,
        )
        print(
            json.dumps(
                {
                    "reclaimed_ports": result.reclaimed_ports,
                    "removed_profiles": result.removed_profiles,
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "retire-dormant-binding":
        if not args.registration_id and not args.chat_url:
            print(
                "pass --registration-id and/or --chat-url",
                file=sys.stderr,
            )
            return 2
        if not str(args.reason or "").strip():
            print("reason must be non-empty", file=sys.stderr)
            return 2
        try:
            result = cdp_registry.retire_dormant_binding(
                registration_id=args.registration_id,
                chat_url=args.chat_url,
                reason=args.reason,
                dry_run=args.dry_run,
                caller_agent=args.caller_agent,
            )
        except Exception as exc:
            from universal_protocol.errors import ProtocolError

            if isinstance(exc, ProtocolError):
                print(json.dumps(exc.to_dict(), indent=2, sort_keys=True), file=sys.stderr)
                return 2
            raise
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    parser.error(f"unknown cmd {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
