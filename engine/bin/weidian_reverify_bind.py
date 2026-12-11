#!/usr/bin/env python3
"""Read-only VPS/source bind resolver (split generatedAt). No VPS POST."""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib.weidian_export import inbox_root
from lib.weidian_reverify import DEFAULT_COMPAT_PAYLOAD, resolve_vps_bind

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", type=Path, default=None)
    ap.add_argument("--compat-payload", type=Path, default=DEFAULT_COMPAT_PAYLOAD)
    args = ap.parse_args(argv)
    inbox = args.inbox or inbox_root()
    compat = args.compat_payload if args.compat_payload.is_file() else None
    rep = resolve_vps_bind(inbox, compat_payload=compat)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep.get("ok") else 2

if __name__ == "__main__":
    raise SystemExit(main())
