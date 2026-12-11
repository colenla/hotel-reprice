#!/usr/bin/env python3
"""Print pending Gmail payloads for agent MCP send_email flush.

Does not send by itself (Gmail MCP is agent-side). Emits JSON lines of
{to, subject, body, file} and optionally --mark-sent after parent sends.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PENDING = Path(__file__).resolve().parent / "pending_gmail"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mark-sent", nargs="*", help="Filenames to move to sent/")
    args = ap.parse_args()
    try:
        from hostex_webhook_supervisor import ensure_async
        ensure_async()
    except Exception:
        pass
    if args.mark_sent is not None and len(args.mark_sent) >= 0 and args.mark_sent != []:
        sent = PENDING / "sent"
        sent.mkdir(parents=True, exist_ok=True)
        for name in args.mark_sent:
            p = PENDING / name
            if p.exists():
                p.rename(sent / name)
                print(json.dumps({"marked": name}))
        return 0
    files = sorted(PENDING.glob("price_change_*.json"))
    out = []
    for p in files:
        try:
            d = json.loads(p.read_text())
        except Exception as e:
            d = {"error": str(e)}
        d["file"] = p.name
        out.append(d)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
