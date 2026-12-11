#!/usr/bin/env python3
"""CLI: atomic publish current strategy ledger to shared weidian inbox (no VPS push)."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.runtime_paths import reprice_state
from lib.weidian_export import DATE_HI_DEFAULT, DATE_LO_DEFAULT, publish_weidian_final_from_ledger

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trigger", default="cli")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--ledger", type=Path, default=None)
    ap.add_argument("--date-lo", default=DATE_LO_DEFAULT)
    ap.add_argument("--date-hi", default=DATE_HI_DEFAULT)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    ledger = args.ledger or (reprice_state() / "strategy_ledger_v1.json")
    res = publish_weidian_final_from_ledger(
        ledger,
        trigger=args.trigger,
        force=bool(args.force),
        date_lo=args.date_lo,
        date_hi=args.date_hi,
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("published") or res.get("deduped") else 1

if __name__ == "__main__":
    raise SystemExit(main())
