#!/usr/bin/env python3
"""CLI for durable pending + claims + production cycle lease.

All mutations go through pipeline_sync.pipeline_lock (same file as monitor mutex).
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline_sync as sync  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list")

    p_build = sub.add_parser("build-event")
    p_build.add_argument("--change-id", required=True)
    p_build.add_argument("--out", required=True)

    p_done = sub.add_parser("mark-done")
    p_done.add_argument("--change-id", required=True)
    p_done.add_argument("--owner-token", required=True)
    p_done.add_argument("--require-write-result", help="JSON path; refuse if n_fail>0")

    p_claim = sub.add_parser("claim")
    p_claim.add_argument("--change-id", required=True)
    p_claim.add_argument("--owner-token", required=True)
    p_claim.add_argument("--lease-s", type=int, default=sync.DEFAULT_CLAIM_LEASE_S)
    p_claim.add_argument("--cycle-owner", default="")

    p_renew_c = sub.add_parser("renew-claim")
    p_renew_c.add_argument("--change-id", required=True)
    p_renew_c.add_argument("--owner-token", required=True)
    p_renew_c.add_argument("--lease-s", type=int, default=sync.DEFAULT_CLAIM_LEASE_S)

    p_rel = sub.add_parser("release-claim")
    p_rel.add_argument("--change-id", required=True)
    p_rel.add_argument("--owner-token", required=True)

    p_acq = sub.add_parser("cycle-acquire")
    p_acq.add_argument("--owner-token", default="")
    p_acq.add_argument("--lease-s", type=int, default=sync.DEFAULT_CYCLE_LEASE_S)
    p_acq.add_argument("--routine", default="")

    p_cren = sub.add_parser("cycle-renew")
    p_cren.add_argument("--owner-token", required=True)
    p_cren.add_argument("--lease-s", type=int, default=sync.DEFAULT_CYCLE_LEASE_S)

    p_crel = sub.add_parser("cycle-release")
    p_crel.add_argument("--owner-token", required=True)

    p_cchk = sub.add_parser("cycle-check")
    p_cchk.add_argument("--owner-token", required=True)

    p_new = sub.add_parser("new-owner-token")

    args = ap.parse_args(argv)

    if args.cmd == "new-owner-token":
        print(json.dumps({"owner_token": str(uuid.uuid4())}))
        return 0

    if args.cmd == "list":
        print(json.dumps(sync.list_open(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "build-event":
        with sync.pipeline_lock():
            processed = set(sync.load_processed_unlocked())
            if args.change_id in processed:
                print(json.dumps({"error": "already_processed", "change_id": args.change_id}, ensure_ascii=False), file=sys.stderr)
                return 6
            it = None
            for row in sync.load_pending_unlocked():
                if row.get("change_id") == args.change_id:
                    it = row
                    break
            if not it:
                print(json.dumps({"error": "change_id_not_in_pending"}, ensure_ascii=False), file=sys.stderr)
                return 5
            ev = sync.build_event(it)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        sync.atomic_write_json(out, ev)
        print(json.dumps({
            "ok": True,
            "out": str(out),
            "kind": ev["kind"],
            "event_id": ev["event_id"],
            "change_id": ev["change_id"],
            "stay_key": ev["stay_key"],
        }, ensure_ascii=False))
        return 0

    if args.cmd == "claim":
        res = sync.claim_change(
            args.change_id,
            args.owner_token,
            lease_s=args.lease_s,
            cycle_owner=args.cycle_owner or args.owner_token,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "renew-claim":
        res = sync.renew_claim(args.change_id, args.owner_token, lease_s=args.lease_s)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "release-claim":
        res = sync.release_claim(args.change_id, args.owner_token)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "mark-done":
        wr = Path(args.require_write_result) if args.require_write_result else None
        res = sync.mark_done(args.change_id, args.owner_token, require_write_result=wr)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "cycle-acquire":
        token = (args.owner_token or "").strip() or str(uuid.uuid4())
        res = sync.cycle_acquire(token, lease_s=args.lease_s, routine=args.routine)
        # always echo token used
        res["owner_token"] = token
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "cycle-renew":
        res = sync.cycle_renew(args.owner_token, lease_s=args.lease_s)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "cycle-release":
        res = sync.cycle_release(args.owner_token)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "cycle-check":
        res = sync.cycle_check(args.owner_token)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    return 5


if __name__ == "__main__":
    raise SystemExit(main())
