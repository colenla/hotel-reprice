#!/usr/bin/env python3
"""Read-only official calendar + physical inventory pull.

Never POST /listings/prices. Known 超团 listings are skipped via lib.chaotuan
(same list as morning pull / on-order verify / writer / reconcile).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "order-monitor" / "bin"))

from lib.channel_writer import build_targets  # noqa: E402
from lib.channel_writer import fetch_calendar_quotes_for_cells
from lib.weidian_reverify import load_token, readonly_calendar_transport
from lib.chaotuan import CHAOTUAN_LISTING_IDS, is_chaotuan_id
import live_manual_review_write as w  # noqa: E402

SH = timezone(timedelta(hours=8))


def now_sh() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--room-types", nargs="*", help="If omitted, all mapped room types")
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args(argv)

    start, end = args.start, args.end
    if date.fromisoformat(end) < date.fromisoformat(start):
        print(json.dumps({"error": "end_before_start"}), file=sys.stderr)
        return 5
    targets = build_targets()
    rooms = list(args.room_types or sorted(targets))
    unknown = [rt for rt in rooms if rt not in targets]
    if unknown:
        print(json.dumps({"error": "unknown_room_types", "room_types": unknown}, ensure_ascii=False), file=sys.stderr)
        return 5

    dates = []
    d = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while d <= last:
        dates.append(d.isoformat())
        d += timedelta(days=1)
    cells = [{"stay_date": ds, "room_type": rt, "P_proposed": 1} for rt in rooms for ds in dates]

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    started = now_sh()
    skipped: list[dict] = []
    quotes = []
    err = None
    token = load_token()
    try:
        transport = readonly_calendar_transport(token)
        quotes = fetch_calendar_quotes_for_cells(cells, transport=transport, skipped_listings=skipped)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    finally:
        token = None
    quotes_at = now_sh()

    inv = {}
    inv_err = None
    try:
        inv = w.inventory_now(start, end)
    except Exception as e:
        inv_err = f"{type(e).__name__}: {e}"
    inv_at = now_sh()

    # capacity from inventory keys: inventory_now already summed; recover cap via targets? skip.
    # Hangpai prices by room/date/channel
    hangpai_quotes = [q for q in quotes if not is_chaotuan_id(q.get("listing_id"))]
    payload = {
        "mode": "readonly_official_calendar_and_inventory",
        "wrote": False,
        "channel_price_post": False,
        "started_at": started,
        "quotes_pulled_at": quotes_at,
        "inventory_pulled_at": inv_at,
        "window": [start, end],
        "room_types": rooms,
        "n_quotes": len(hangpai_quotes),
        "n_skipped_chaotuan": len(skipped),
        "skipped_chaotuan": skipped,
        "shared_chaotuan_ids": sorted(CHAOTUAN_LISTING_IDS),
        "error": err,
        "inventory_error": inv_err,
        "quotes": hangpai_quotes,
        "inventory": inv,
    }
    (out / "official_readonly_pull.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    compact = {k: payload[k] for k in payload if k not in {"quotes"}}
    print(json.dumps(compact, ensure_ascii=False, indent=2))
    if err:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
