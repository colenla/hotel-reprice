#!/usr/bin/env python3
"""Clear PENDING_DELIVERY only when ACK proves same-batch verified success."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.weidian_ack import clear_pending_if_safe
from lib.weidian_export import inbox_root

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", type=Path, default=None)
    ap.add_argument("--apply", action="store_true", help="actually clear; default dry-run")
    args = ap.parse_args(argv)
    root = args.inbox or inbox_root()
    rep = clear_pending_if_safe(root, dry_run=not args.apply)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if rep.get("cleared") or rep.get("decision") in ("no_pending", "would_clear", "pending_already_absent"):
        return 0
    if rep.get("decision") in ("no_verified_success_ack", "race_ack_batch_ne_pending", "ack_ok_but_not_for_pending", "pending_changed_underfoot", "refuse_clear_batch_mismatch"):
        return 2
    return 1

if __name__ == "__main__":
    raise SystemExit(main())
