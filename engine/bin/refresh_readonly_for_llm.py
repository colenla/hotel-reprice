#!/usr/bin/env python3
"""GET availabilities + POST /listings/calendar (query only) for requested dates.
Never POST /listings/prices. Token never printed.
"""
from __future__ import annotations

import os

import argparse
import sys
import csv
import json
import ssl
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "logs" / "llm_propose_20261119"
BASE = "https://api.myhostex.com/v3"
REPO = Path(__file__).resolve().parents[2]
TOKEN_PATH = Path(os.environ.get("HOSTEX_ACCESS_TOKEN_FILE", str(REPO / "config" / "secrets" / "hostex-access-token")))
TOKEN_FALLBACK = Path(os.environ.get("HOSTEX_ACCESS_TOKEN_FALLBACK", str(TOKEN_PATH)))
MAP = Path(os.environ.get("HOSTEX_LISTING_MAP", str(REPO / "config" / "listing_map.example.json")))
sys.path.insert(0, str(ROOT))
from lib.date_scope import query_range
ALLOWED = {
    ("GET", "/properties"),
    ("GET", "/room_types"),
    ("GET", "/availabilities"),
    ("POST", "/listings/calendar"),
}
SH = timezone(timedelta(hours=8))
_TOKEN = None
CALLS = []


def now_sh():
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def load_token():
    global _TOKEN
    p = TOKEN_PATH if TOKEN_PATH.is_file() else TOKEN_FALLBACK
    _TOKEN = p.read_text().strip()
    if not _TOKEN:
        raise RuntimeError("empty token")


def wipe():
    global _TOKEN
    _TOKEN = None


def api(method, path, query=None, body=None, timeout=90):
    if (method, path) not in ALLOWED:
        raise RuntimeError(f"blocked {method} {path}")
    if path == "/listings/prices" or "prices" in path and method == "POST" and path != "/listings/calendar":
        raise RuntimeError("price write blocked")
    url = BASE + path
    if query:
        url += "?" + urlencode(query, doseq=True)
    data = None
    headers = {
        "Hostex-Access-Token": _TOKEN,
        "Accept": "application/json",
        "User-Agent": "keyi-llm-propose-readonly/20261119",
    }
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, method=method, headers=headers)
    t0 = time.time()
    try:
        with urlopen(req, context=ssl.create_default_context(), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            http_status = resp.status
    except HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        http_status = e.code
    except URLError as e:
        raise RuntimeError(f"network {e}") from e
    parsed = json.loads(raw)
    ok = http_status == 200 and parsed.get("error_code") == 200
    CALLS.append({
        "ts": now_sh(), "method": method, "path": path,
        "http_status": http_status, "error_code": parsed.get("error_code"),
        "ok": ok, "elapsed_s": round(time.time() - t0, 3),
    })
    if not ok and not (method == "POST" and path == "/listings/calendar" and parsed.get("error_code") == 403):
        if http_status == 401 or parsed.get("error_code") == 401:
            raise RuntimeError("auth failed")
        if method != "POST" or path != "/listings/calendar":
            raise RuntimeError(f"API {method} {path} http={http_status} ec={parsed.get('error_code')} em={parsed.get('error_msg')}")
    return parsed


def parse_avail(data):
    result = {}
    payload = data.get("data") or {}
    seq = payload.get("availabilities") or payload.get("properties") or payload.get("days") or []

    def coerce(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return v > 0
        if isinstance(v, str):
            return v.lower() in ("available", "open", "true", "yes", "1")
        return None

    if not isinstance(seq, list):
        return result
    for item in seq:
        if not isinstance(item, dict):
            continue
        if "date" in item and isinstance(item.get("properties"), list):
            for pr in item["properties"]:
                if isinstance(pr, dict) and pr.get("id") is not None:
                    av = coerce(pr.get("available") if "available" in pr else pr.get("availability"))
                    if av is not None:
                        result[(item["date"], int(pr["id"]))] = bool(av)
        elif ("property_id" in item or "id" in item) and isinstance(
            item.get("days") or item.get("dates") or item.get("availabilities"), list
        ):
            pid = int(item.get("property_id") or item.get("id"))
            for day in item.get("days") or item.get("dates") or item.get("availabilities"):
                if isinstance(day, dict) and day.get("date"):
                    av = coerce(day.get("available") if "available" in day else day.get("availability"))
                    if av is not None:
                        result[(day["date"], pid)] = bool(av)
        elif "date" in item and ("property_id" in item or "id" in item):
            pid = int(item.get("property_id") or item.get("id"))
            av = coerce(item.get("available") if "available" in item else item.get("availability"))
            if av is not None:
                result[(item["date"], pid)] = bool(av)
    return result


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-date")
    ap.add_argument("--end-date")
    args = ap.parse_args(argv)
    START, END = query_range(args.start_date, args.end_date)
    OUT.mkdir(parents=True, exist_ok=True)
    pulled_at = now_sh()
    load_token()
    try:
        prop_to_rt = {}
        offset = 0
        while True:
            raw = api("GET", "/room_types", {"offset": offset, "limit": 100})
            chunk = (raw.get("data") or {}).get("room_types") or []
            for rt in chunk:
                title = rt.get("title") or rt.get("name") or ""
                rooms = rt.get("rooms") or rt.get("properties") or rt.get("property_ids") or []
                if isinstance(rooms, list):
                    for item in rooms:
                        if isinstance(item, dict):
                            pid = item.get("id") or item.get("property_id")
                            if pid is not None:
                                prop_to_rt[int(pid)] = title
                        elif isinstance(item, (int, str)) and str(item).isdigit():
                            prop_to_rt[int(item)] = title
            if len(chunk) < 100:
                break
            offset += 100
            time.sleep(0.15)

        prop_ids = []
        offset = 0
        while True:
            raw = api("GET", "/properties", {"offset": offset, "limit": 100})
            chunk = (raw.get("data") or {}).get("properties") or []
            for pr in chunk:
                if pr.get("id") is not None:
                    prop_ids.append(int(pr["id"]))
            if len(chunk) < 100:
                break
            offset += 100
            time.sleep(0.15)

        avail_raw = api("GET", "/availabilities", {
            "property_ids": ",".join(str(i) for i in prop_ids),
            "start_date": START,
            "end_date": END,
        })
        avail_map = parse_avail(avail_raw)
        caps = defaultdict(int)
        for pid, rt in prop_to_rt.items():
            caps[rt] += 1
        inv_rows = []
        from datetime import date as date_cls
        d0 = date_cls.fromisoformat(START)
        d1 = date_cls.fromisoformat(END)
        dates = []
        while d0 <= d1:
            dates.append(d0.isoformat())
            d0 += timedelta(days=1)
        for rt, cap in caps.items():
            pids = [p for p, r in prop_to_rt.items() if r == rt]
            for ds in dates:
                known = sum(1 for p in pids if (ds, p) in avail_map)
                avail_c = sum(1 for p in pids if avail_map.get((ds, p)) is True)
                inv_rows.append({
                    "pulled_at": pulled_at,
                    "date": ds,
                    "room_type": rt,
                    "capacity_rooms": cap,
                    "available_rooms": avail_c if known else "",
                    "known_props": known,
                    "caliber": "physical_availability_GET_availabilities",
                })

        # Meituan calendar query (read)
        listing_map = json.loads(MAP.read_text())
        mei = [x for x in listing_map if x.get("channel_type") == "meituan_hotel"]
        id2rt = {(x["channel_type"], str(x["listing_id"])): x["room_type"] for x in mei}
        targets = [{"channel_type": "meituan_hotel", "listing_id": str(x["listing_id"])} for x in mei]
        cal_rows = []
        denials = []

        def consume(payload):
            seq = []
            if isinstance(payload, dict):
                seq = payload.get("listings") or payload.get("calendars") or payload.get("days") or []
                if not seq and "listing_id" in payload:
                    seq = [payload]
            elif isinstance(payload, list):
                seq = payload
            for item in seq:
                if not isinstance(item, dict):
                    continue
                ch = item.get("channel_type") or "meituan_hotel"
                lid = str(item.get("listing_id") or "")
                rt = id2rt.get((ch, lid), "")
                days = item.get("days") or item.get("calendar") or item.get("dates") or []
                if not days and "date" in item:
                    days = [item]
                for day in days:
                    if not isinstance(day, dict):
                        continue
                    d = day.get("date")
                    if not d or d < START or d > END:
                        continue
                    cal_rows.append({
                        "pulled_at": pulled_at,
                        "date": d,
                        "room_type": rt,
                        "calendar_price": day.get("price"),
                        "price_kind": "channel_sell_price",
                        "channel_inventory": day.get("inventory") if "inventory" in day else day.get("available"),
                        "caliber": "meituan_listing_sell_P_POST_listings_calendar_query",
                        "not_ota_frontend": "yes",
                    })

        def fetch_batch(batch):
            raw = api("POST", "/listings/calendar", body={
                "start_date": START,
                "end_date": END,
                "listings": batch,
            })
            if isinstance(raw, dict) and raw.get("error_code") == 403:
                if len(batch) == 1:
                    denials.append({
                        "room_type": id2rt.get((batch[0]["channel_type"], str(batch[0]["listing_id"])), ""),
                        "error_code": 403,
                        "error_msg": str(raw.get("error_msg") or "")[:120],
                    })
                    return
                mid = max(1, len(batch) // 2)
                fetch_batch(batch[:mid])
                fetch_batch(batch[mid:])
                return
            consume(raw.get("data") or {})

        for i in range(0, len(targets), 20):
            fetch_batch(targets[i:i + 20])
            time.sleep(0.2)

        # prefer standard package row per room_type: if duplicates, take max price as conservative listing read
        # (some room types have 2 meituan listings). For propose we want primary/standard — use median/min of known
        # Prior collect used "meituan_standard" — if multiple, keep the one closest to strategy seed later in LLM step.
        with (OUT / "physical_inventory.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(inv_rows[0].keys()))
            w.writeheader()
            w.writerows(inv_rows)
        # strip any accidental listing ids from cal before private save — keep private with room_type only for LLM
        anon = [{k: v for k, v in r.items()} for r in cal_rows]
        with (OUT / "meituan_calendar_prices.csv").open("w", newline="", encoding="utf-8") as f:
            fields = ["pulled_at", "date", "room_type", "calendar_price", "price_kind",
                      "channel_inventory", "caliber", "not_ota_frontend"]
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(anon)
        meta = {
            "pulled_at": pulled_at,
            "window": [START, END],
            "calls": CALLS,
            "n_inv_rows": len(inv_rows),
            "n_cal_rows": len(cal_rows),
            "n_denials": len(denials),
            "denials_room_types": [d.get("room_type") for d in denials],
            "note": "POST /listings/calendar is read query; no /listings/prices",
        }
        (OUT / "refresh_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({
            "pulled_at": pulled_at,
            "n_inv": len(inv_rows),
            "n_cal": len(cal_rows),
            "n_denials": len(denials),
            "channel_price_post": False,
        }, ensure_ascii=False))
    finally:
        wipe()


if __name__ == "__main__":
    main()
