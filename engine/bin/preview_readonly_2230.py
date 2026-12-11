#!/usr/bin/env python3
"""Real GET-only preview for requested dates. No POST prices.

Live: properties + room_types + availabilities.
Sell P reference: strategy ledger (freeze seed) + last Meituan listing snapshot
(official calendar POST query avoided this round to keep zero POST).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.constants import WRITE_DATE_HI, WRITE_DATE_LO
from lib.date_scope import query_range, valid_stay_date
from lib.history_inputs import build_history_bundle
from lib.apply_rules import history_refs_for_date
from lib.hostex_readonly import CALLS, api_get, load_token, wipe
from lib.protection import ProtectionStore
from lib.strategy_ledger import StrategyLedger

SH = timezone(timedelta(hours=8))
DELIVER = Path("/workspace/deliverables/keyi-auto-reprice-2230-preview-20261119")
LOGS = ROOT / "logs"
STATE = ROOT / "state"
MEITUAN = Path("/workspace/deliverables/keyi-official-calendar-20261119-now/03_meituan_standard_sell_P.csv")


def now_sh() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def load_meituan_map() -> tuple[dict[tuple[str, str], int], str | None]:
    out = {}
    pulled = None
    if not MEITUAN.is_file():
        return out, None
    for r in csv.DictReader(open(MEITUAN, encoding="utf-8")):
        pulled = pulled or r.get("pulled_at")
        if valid_stay_date(r["date"]):
            out[(r["date"], r["room_type"])] = int(float(r["meituan_standard_sell_P"]))
    return out, pulled


def parse_avail(data: dict) -> dict[tuple[str, int], bool]:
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
        if "date" in item and ("property_id" in item or "id" in item) and "properties" not in item:
            pid = int(item.get("property_id") or item.get("id"))
            av = coerce(item.get("available") if "available" in item else item.get("availability"))
            if av is not None:
                result[(item["date"], pid)] = bool(av)
        elif "date" in item and isinstance(item.get("properties"), list):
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
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-date")
    ap.add_argument("--end-date")
    args = ap.parse_args(argv)
    start, end = query_range(args.start_date, args.end_date)
    LOGS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)
    DELIVER.mkdir(parents=True, exist_ok=True)
    pulled_at = now_sh()
    load_token()
    try:
        # room types + properties
        prop_to_rt = {}
        offset = 0
        while offset <= 5000:
            raw = api_get("/room_types", {"offset": offset, "limit": 100})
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
        while offset <= 5000:
            raw = api_get("/properties", {"offset": offset, "limit": 100})
            chunk = (raw.get("data") or {}).get("properties") or []
            for pr in chunk:
                if pr.get("id") is not None:
                    prop_ids.append(int(pr["id"]))
            if len(chunk) < 100:
                break
            offset += 100
            time.sleep(0.15)

        avail_raw = api_get("/availabilities", {
            "property_ids": ",".join(str(i) for i in prop_ids),
            "start_date": start,
            "end_date": end,
        })
        avail_map = parse_avail(avail_raw)

        # rollup available by room_type × date
        caps = defaultdict(int)
        for pid, rt in prop_to_rt.items():
            caps[rt] += 1
        inv = {}
        d0 = datetime.fromisoformat(start).date()
        d1 = datetime.fromisoformat(end).date()
        dates = []
        while d0 <= d1:
            dates.append(d0.isoformat())
            d0 += timedelta(days=1)
        for rt, cap in caps.items():
            pids = [p for p, r in prop_to_rt.items() if r == rt]
            for ds in dates:
                known = sum(1 for p in pids if (ds, p) in avail_map)
                avail_c = sum(1 for p in pids if avail_map.get((ds, p)) is True)
                inv[(ds, rt)] = {"capacity": cap, "available": avail_c if known else None, "known": known}

        ledger = StrategyLedger(STATE / "strategy_ledger_v1.json").load()
        if not ledger.data.get("cells"):
            n = ledger.seed_from_freeze_if_empty()
            ledger.save()
        prot = ProtectionStore(STATE / "protection_windows.json").load()
        meituan, mei_pulled = load_meituan_map()
        hist = build_history_bundle()

        rows = []
        for key, cell in sorted(ledger.data["cells"].items()):
            ds, rt = cell["stay_date"], cell["room_type"]
            P_strat = cell["P_strategy"]
            P_list = meituan.get((ds, rt))
            inv_row = inv.get((ds, rt), {})
            w = prot.active(ds, rt)
            # No LLM artifact in this preview → cannot invent suggested P
            if w:
                reason = "持有（进单保护未到期）"
                change = "持有"
                P_sug = None
            else:
                reason = "持有（缺大模型决策产物，禁公式代填；早上8点路径需历史重算产物）"
                change = "持有"
                P_sug = None
            # drift hint vs last listing snapshot (not a write suggestion)
            drift = None
            if P_list is not None and P_strat is not None:
                drift = int(P_list) - int(P_strat)
            rows.append({
                "stay_date": ds,
                "room_type": rt,
                "P_live_listing_snapshot": P_list,
                "listing_snapshot_pulled_at": mei_pulled,
                "P_strategy_current": P_strat,
                "P_suggested": P_sug,
                "change": change,
                "reason": reason,
                "available_rooms": inv_row.get("available"),
                "capacity_rooms": inv_row.get("capacity"),
                "protection_until": (w or {}).get("until"),
                "listing_vs_strategy_delta": drift,
                "would_write": False,
            })

        # Also note: if inventory decreased vs prior snapshot file, flag for morning take-higher readiness
        prior_inv = {}
        prior_path = Path("/workspace/deliverables/keyi-official-calendar-20261119-now/02_physical_inventory_by_room_type.csv")
        if prior_path.is_file():
            for r in csv.DictReader(open(prior_path, encoding="utf-8")):
                if valid_stay_date(r["date"]):
                    prior_inv[(r["date"], r["room_type"])] = int(r["available_rooms"]) if r.get("available_rooms") != "" else None
        for row in rows:
            key = (row["stay_date"], row["room_type"])
            before = prior_inv.get(key)
            now = row["available_rooms"]
            if before is not None and now is not None and now < before:
                row["inventory_decreased_vs_0937_snapshot"] = True
                row["available_before_snapshot"] = before
                if row["P_suggested"] is None:
                    row["reason"] = (
                        "余房较09:37快照减少——若早上8点重算且有LLM产物，才可对建议价与现策略价取高；"
                        "本预览仍无LLM产物故持有"
                    )
            else:
                row["inventory_decreased_vs_0937_snapshot"] = False

        summary = {
            "pulled_at": pulled_at,
            "mode": "readonly_preview_requested_dates",
            "write_window": [WRITE_DATE_LO, WRITE_DATE_HI],
            "n_cells": len(rows),
            "n_would_write": 0,
            "n_hold": len(rows),
            "n_inventory_decreased_vs_prior_snapshot": sum(
                1 for r in rows if r.get("inventory_decreased_vs_0937_snapshot")
            ),
            "channel_post": False,
            "methods": [c for c in CALLS],
            "history_ok": hist["has_minimum_history_for_window"],
            "weekday_listing_refs": hist.get("weekday_listing_refs"),
            "do_not_compare_contract_yingde_to_listing_P": True,
            "history_calibers": [
                {"name": s["name"], "caliber": s["caliber"], "pulled_at": s.get("pulled_at"), "limitation": s.get("limitation")}
                for s in hist["sources"]
            ],
            "engine_status": "dry_run_ready_not_live",
            "note": "建议价为空=缺LLM产物；引擎拒绝固定公式代填。验收通过并显式授权前不得 --live / POST。",
            "master_policy_version": "2026-11-19-t30-user",
            "confirmed_rules": "docs/00_CONFIRMED_EXEC_RULES_1510.md",
        }

        # write deliverables (desensitized — no listing ids, names, phones)
        (DELIVER / "00_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        with (DELIVER / "01_cell_preview.csv").open("w", encoding="utf-8", newline="") as f:
            fields = [
                "stay_date", "room_type", "P_strategy_current", "P_live_listing_snapshot",
                "P_suggested", "change", "reason", "available_rooms", "capacity_rooms",
                "inventory_decreased_vs_0937_snapshot", "listing_vs_strategy_delta", "would_write",
            ]
            import csv as _csv
            w = _csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow(r)
        (DELIVER / "02_cells.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")

        # short human summary counts
        by_reason = defaultdict(int)
        for r in rows:
            by_reason[r["change"]] += 1
        brief = {
            "pulled_at": pulled_at,
            "cells": len(rows),
            "would_change": 0,
            "hold": by_reason.get("持有", 0),
            "inventory_decreased_flags": summary["n_inventory_decreased_vs_prior_snapshot"],
            "sample_hold": rows[:3],
        }
        (DELIVER / "03_brief_for_user.json").write_text(json.dumps(brief, ensure_ascii=False, indent=2) + "\n")
        (LOGS / "last_preview.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")

        readme = f"""# 自动改价引擎只读预览（本次预览不写价）

- pulled_at: {pulled_at}
- 格子: {len(rows)}；会写: 0；持有: {len(rows)}
- 物理余房: 本轮 GET /availabilities 新鲜拉取
- 挂牌现价对照: 09:37 Meituan 日历快照（本轮为保持零 POST，未再打日历查询接口）
- 建议价: 全部为空——缺大模型决策产物，禁止公式代填
- 余房较 09:37 快照减少的格子: {summary['n_inventory_decreased_vs_prior_snapshot']}（仅标记；取高规则要等 8:00+LLM）
- **未**创建写价 routine；**未** POST /listings/prices
"""
        (DELIVER / "README.md").write_text(readme, encoding="utf-8")
        files = sorted(p for p in DELIVER.iterdir() if p.is_file() and p.name != "SHA256SUMS.txt")
        (DELIVER / "SHA256SUMS.txt").write_text(
            "\n".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in files) + "\n"
        )
        print(json.dumps({
            "pulled_at": pulled_at,
            "n_cells": len(rows),
            "would_write": 0,
            "inv_decreased_flags": summary["n_inventory_decreased_vs_prior_snapshot"],
            "channel_post": False,
            "deliver": str(DELIVER),
        }, ensure_ascii=False))
        return 0
    finally:
        wipe()


if __name__ == "__main__":
    if any(a in ("--write", "--repair", "--post", "--live") for a in sys.argv[1:]):
        print("WRITE_FLAGS_FORBIDDEN_ON_PREVIEW", file=sys.stderr)
        raise SystemExit(5)
    raise SystemExit(main())
