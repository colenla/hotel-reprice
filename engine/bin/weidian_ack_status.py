#!/usr/bin/env python3
"""Read-only weidian ACK / pending status (desensitized JSON)."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.weidian_ack import evaluate_inbox
from lib.weidian_export import inbox_root

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", type=Path, default=None)
    args = ap.parse_args(argv)
    root = args.inbox or inbox_root()
    rep = evaluate_inbox(root)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
