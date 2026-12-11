#!/usr/bin/env python3
"""Convert platform <webhook_event> JSON → on-order event.json shape (offline helper).

This does NOT write prices. It does NOT call Hostex.
Synthetic / dry_run_only wakes produce a marker file and refuse live.

Usage:
  python3 webhook_wake_adapter.py --wake-json /path/wake.json --out-event /path/event.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


HOSTEX_TO_KIND = {
    "reservation_created": "new",
    "reservation_updated": "status_change",  # parent/LLM may refine to date_change after GET
    "reservation_cancelled": "cancelled",
}


def adapt(wake: dict) -> dict:
    synthetic = bool(wake.get("synthetic") or wake.get("dry_run_only"))
    ev = wake.get("event") or {}
    hostex_event = str(ev.get("event") or "")
    kind = HOSTEX_TO_KIND.get(hostex_event, "status_change")
    out = {
        "schema": "keyi.on_order.event.v1",
        "kind": kind,
        "event_id": str(ev.get("event_id") or ""),
        "stay_key": str(ev.get("stay_code") or ev.get("reservation_code") or ev.get("event_id") or ""),
        "reservation_code": ev.get("reservation_code"),
        "stay_code": ev.get("stay_code"),
        "property_id": ev.get("property_id"),
        "hostex_event": hostex_event,
        "timestamp": ev.get("timestamp"),
        "synthetic": synthetic,
        "dry_run_only": synthetic or bool(wake.get("dry_run_only")),
        "write_prices": False if synthetic or wake.get("dry_run_only") else None,
        "note": (
            "Thin wake only. Bot must GET /reservations for check_in/out/room_type "
            "before on-order. Synthetic → never POST prices."
        ),
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wake-json", required=True)
    ap.add_argument("--out-event", required=True)
    args = ap.parse_args()
    wake = json.loads(Path(args.wake_json).read_text(encoding="utf-8"))
    # Accept either raw platform body or nested
    if "event" not in wake and "body" in wake:
        wake = wake["body"] if isinstance(wake["body"], dict) else wake
    out = adapt(wake)
    Path(args.out_event).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "out": args.out_event, "dry_run_only": out["dry_run_only"]}, ensure_ascii=False))
    if out["dry_run_only"]:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
