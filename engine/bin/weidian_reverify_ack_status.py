#!/usr/bin/env python3
"""Read-only reverify ACK / pending status. Default dry-run clear."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.weidian_export import inbox_root
from lib.weidian_reverify import clear_reverify_pending_if_safe, evaluate_reverify_inbox

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", type=Path, default=None)
    ap.add_argument("--clear", action="store_true", help="Apply safe pending clear (default is status only)")
    ap.add_argument("--apply", action="store_true", help="With --clear, actually unlink PENDING_REVERIFY")
    args = ap.parse_args(argv)
    inbox = args.inbox or inbox_root()
    if args.clear:
        rep = clear_reverify_pending_if_safe(inbox, dry_run=not args.apply)
    else:
        rep = evaluate_reverify_inbox(inbox)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
