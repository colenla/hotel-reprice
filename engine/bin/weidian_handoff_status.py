#!/usr/bin/env python3
"""Read-only weidian handoff status (desensitized JSON). Never POSTs or clears PENDING."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.weidian_export import inbox_root
from lib.weidian_handoff_status import evaluate_handoff_status

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", type=Path, default=None)
    ap.add_argument("--ledger", type=Path, default=None)
    args = ap.parse_args(argv)
    root = args.inbox or inbox_root()
    rep = evaluate_handoff_status(root, ledger_path=args.ledger)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
