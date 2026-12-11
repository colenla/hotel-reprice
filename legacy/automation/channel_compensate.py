#!/usr/bin/env python3
"""在既有改价路径内补偿微店半价与抖音=微店。

即使本轮主价 0 写，也在任务既定日期范围内核验并修补可确定偏差。
不写美团/携程，不写库存，不多 listing 冲突时不任选/平均。
空价不当成 0。持久队列 + 文件锁。调用方负责把修补格并进报告；本模块不发信、不写 pending_gmail。
"""
from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from forward_anchor_ledger import unique_meituan_price
from hostex_pricing_lib import (
    DATA,
    TT_CHANNEL,
    ZK_CHANNEL,
    fetch_calendar,
    group_ranges,
    half_of_meituan,
    listing_tiktok,
    listing_zhukeyun,
    load_listing_map,
    load_tiktok_sync_config,
    sync_tiktok_same_as_zhukeyun,
    tiktok_sync_enabled,
    write_prices,
    verify_tiktok_same_as_zhukeyun,
    verify_zhukeyun_half,
)

QUEUE_PATH = Path(__file__).resolve().parent / "channel_repair_queue.json"


def _acquire(lockp: Path):
    lockp.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lockp, "a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def load_queue(path: Path | None = None) -> dict:
    p = path or QUEUE_PATH
    if not p.exists():
        return {"version": 1, "cells": {}}
    try:
        data = json.loads(p.read_text())
    except Exception:
        return {"version": 1, "cells": {}}
    if not isinstance(data, dict):
        return {"version": 1, "cells": {}}
    data.setdefault("version", 1)
    data.setdefault("cells", {})
    return data


def save_queue(data: dict, path: Path | None = None) -> None:
    p = path or QUEUE_PATH
    lockp = Path(str(p) + ".lock")
    fh = _acquire(lockp)
    try:
        _atomic_write(p, data)
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _qkey(rt: str, ds: str, channel: str) -> str:
    return f"{rt}|{ds}|{channel}"


def _fetch_channel_cals(start: str, end: str, lm: list[dict], tt_cfg: dict) -> dict:
    mt = [x for x in lm if x.get("channel_type") == "meituan_hotel"]
    zk = [x for x in lm if x.get("channel_type") == ZK_CHANNEL]
    tt = []
    for x in (tt_cfg.get("listings") or []):
        if isinstance(x, dict) and x.get("listing_id") and x.get("room_type"):
            tt.append({
                "listing_id": x["listing_id"],
                "channel_type": TT_CHANNEL,
                "room_type": x["room_type"],
            })
    out = {"ok": True, "request_ids": {}, "error": None}

    def grab(tag, listings):
        if not listings:
            return {"error_code": 200, "data": {"listings": []}, "request_id": None}
        cal = fetch_calendar(listings, start, end)
        out["request_ids"][tag] = cal.get("request_id")
        if cal.get("error_code") != 200:
            out["ok"] = False
            out["error"] = f"{tag}:{cal.get('error_code')}:{cal.get('error_msg')}"
        return cal

    out["meituan"] = grab("meituan", mt)
    out["zhukeyun"] = grab("zhukeyun", zk)
    out["tiktok"] = grab("tiktok", tt) if tt else {"error_code": 200, "data": {"listings": []}}
    return out


def _index_prices(cal: dict, lm_or_tt: list[dict], id_key="listing_id") -> dict[tuple[str, str], list[dict]]:
    id2 = {x["listing_id"]: x for x in lm_or_tt if x.get("listing_id")}
    by: dict[tuple[str, str], list[dict]] = {}
    for L in (cal.get("data") or {}).get("listings") or []:
        meta = id2.get(L.get("listing_id"))
        if not meta:
            continue
        rt = meta.get("room_type")
        for day in L.get("calendar") or []:
            ds = day.get("date")
            if not ds:
                continue
            by.setdefault((rt, ds), []).append({
                "listing_id": L.get("listing_id"),
                "price": day.get("price"),
                "inventory": day.get("inventory"),
            })
    return by


def plan_channel_repairs(
    start: str,
    end: str,
    *,
    lm: list[dict] | None = None,
    tt_cfg: dict | None = None,
    fetched: dict | None = None,
) -> dict:
    """只读规划：可确定的微店/抖音偏差，及必须跳过的歧义格。"""
    lm = lm if lm is not None else load_listing_map()
    tt_cfg = tt_cfg if tt_cfg is not None else load_tiktok_sync_config()
    fetched = fetched if fetched is not None else _fetch_channel_cals(start, end, lm, tt_cfg)
    if not fetched.get("ok"):
        return {
            "ok": False,
            "error": fetched.get("error"),
            "request_ids": fetched.get("request_ids"),
            "zk_writes": [],
            "tt_writes": [],
            "skipped_conflicts": [],
            "skipped_empty_meituan": [],
            "already_aligned": 0,
        }
    mt_idx = _index_prices(fetched["meituan"], [x for x in lm if x.get("channel_type") == "meituan_hotel"])
    zk_idx = _index_prices(fetched["zhukeyun"], [x for x in lm if x.get("channel_type") == ZK_CHANNEL])
    tt_listings = [
        {"listing_id": x["listing_id"], "room_type": x["room_type"], "channel_type": TT_CHANNEL}
        for x in (tt_cfg.get("listings") or [])
        if isinstance(x, dict) and x.get("listing_id")
    ]
    tt_idx = _index_prices(fetched.get("tiktok") or {}, tt_listings)
    tt_on = tiktok_sync_enabled(tt_cfg)

    zk_writes = []
    tt_writes = []
    conflicts = []
    empty_mt = []
    aligned = 0
    rts = sorted({x.get("room_type") for x in lm if x.get("room_type")})
    # dates from meituan index
    dates = sorted({ds for (rt, ds) in mt_idx if start <= ds <= end})
    for ds in dates:
        for rt in rts:
            mt_list = mt_idx.get((rt, ds)) or []
            mt_price, status, vals = unique_meituan_price([x.get("price") for x in mt_list])
            if status == "meituan_listing_conflict":
                conflicts.append({
                    "rt": rt, "date": ds, "meituan_prices": vals,
                    "listings": mt_list,
                    "reason": "meituan_listing_conflict",
                    "skip": True,
                    "note": "listing_map 无权威主键，多 listing 不同价，跳过该格微店/抖音，不任选不平均，不改美团",
                })
                continue
            if mt_price is None:
                empty_mt.append({"rt": rt, "date": ds, "reason": "meituan_empty"})
                continue
            expect_zk = half_of_meituan(mt_price)
            zk_got = None
            zk_cells = zk_idx.get((rt, ds)) or []
            if zk_cells:
                # zhukeyun is 1 listing per room
                raw = zk_cells[0].get("price")
                zk_got = int(raw) if raw is not None else None
            zk_need = zk_got is None or int(zk_got) != int(expect_zk)
            if zk_need:
                zk_writes.append({
                    "rt": rt, "date": ds,
                    "meituan": int(mt_price),
                    "got_zhukeyun": zk_got,
                    "expect_zhukeyun": int(expect_zk),
                    "empty_zhukeyun": zk_got is None,
                })
            final_zk = int(expect_zk)  # target after successful zk write or already aligned
            if not zk_need:
                aligned += 1
            if not tt_on:
                continue
            tt_got = None
            tt_cells = tt_idx.get((rt, ds)) or []
            if tt_cells:
                raw = tt_cells[0].get("price")
                tt_got = int(raw) if raw is not None else None
            # 抖音目标 = 最终微店卖价
            if tt_got is None or int(tt_got) != int(final_zk):
                tt_writes.append({
                    "rt": rt, "date": ds,
                    "got_tiktok": tt_got,
                    "expect_tiktok": int(final_zk),
                    "empty_tiktok": tt_got is None,
                    "depends_on_zhukeyun_write": zk_need,
                })
            elif not zk_need:
                aligned += 1
    return {
        "ok": True,
        "request_ids": fetched.get("request_ids"),
        "zk_writes": zk_writes,
        "tt_writes": tt_writes,
        "skipped_conflicts": conflicts,
        "skipped_empty_meituan": empty_mt,
        "already_aligned": aligned,
        "tiktok_enabled": tt_on,
        "range": [start, end],
    }


def _write_grouped(channel: str, listing_id: str, day_prices: list[tuple[str, int]]) -> dict:
    ranges = group_ranges(day_prices)
    resp = write_prices(channel, listing_id, ranges)
    return {
        "ok": resp.get("error_code") == 200,
        "error_code": resp.get("error_code"),
        "error_msg": resp.get("error_msg"),
        "request_id": resp.get("request_id"),
        "n_days": len(day_prices),
        "n_ranges": len(ranges),
        "listing_id": listing_id,
        "channel_type": channel,
    }


def apply_channel_repairs(
    plan: dict,
    *,
    lm: list[dict] | None = None,
    tt_cfg: dict | None = None,
    dry_run: bool = False,
    path_queue: Path | None = None,
) -> dict:
    """执行规划中的微店/抖音写价并逐格官方读回。不写美团/携程。"""
    lm = lm if lm is not None else load_listing_map()
    tt_cfg = tt_cfg if tt_cfg is not None else load_tiktok_sync_config()
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")
    zk_items = list(plan.get("zk_writes") or [])
    tt_items = list(plan.get("tt_writes") or [])
    changes = []
    failures = []
    write_log = []

    if dry_run:
        for z in zk_items:
            changes.append({
                "rt": z["rt"], "date": z["date"], "action": "渠道修补·微店",
                "P_cur": z.get("got_zhukeyun"), "P_new": z["expect_zhukeyun"],
                "trigger_source": "渠道补偿", "dry_run": True,
            })
        for t in tt_items:
            changes.append({
                "rt": t["rt"], "date": t["date"], "action": "渠道修补·抖音",
                "P_cur": t.get("got_tiktok"), "P_new": t["expect_tiktok"],
                "trigger_source": "渠道补偿", "dry_run": True,
            })
        return {
            "ok": True, "dry_run": True, "n_zk": len(zk_items), "n_tt": len(tt_items),
            "changes": changes, "failures": [], "verify": None, "ts": ts,
            "skipped_conflicts": plan.get("skipped_conflicts") or [],
        }

    # group zk by rt
    by_rt_zk: dict[str, list[tuple[str, int]]] = {}
    for z in zk_items:
        by_rt_zk.setdefault(z["rt"], []).append((z["date"], int(z["expect_zhukeyun"])))
    for rt, pairs in sorted(by_rt_zk.items()):
        listing = listing_zhukeyun(lm, rt)
        if not listing:
            failures.append(f"missing_zhukeyun_listing:{rt}")
            continue
        resp = _write_grouped(ZK_CHANNEL, listing["listing_id"], pairs)
        write_log.append({"rt": rt, **resp, "kind": "zhukeyun"})
        if not resp["ok"]:
            failures.append(f"zhukeyun:{rt}:{resp.get('error_msg')}")
            for ds, p in pairs:
                _queue_fail(rt, ds, "zhukeyun", p, resp, path_queue)
        else:
            for ds, p in pairs:
                z = next(x for x in zk_items if x["rt"] == rt and x["date"] == ds)
                changes.append({
                    "rt": rt, "date": ds, "action": "渠道修补·微店",
                    "P_cur": z.get("got_zhukeyun"), "P_new": p,
                    "meituan": z.get("meituan"),
                    "trigger_source": "渠道补偿",
                })
                _queue_clear(rt, ds, "zhukeyun", path_queue)

    zk_pairs_for_verify = [
        (z["rt"], z["date"], int(z["meituan"]))
        for z in zk_items
        if not any(f.startswith(f"zhukeyun:{z['rt']}:") for f in failures)
    ]
    zk_verify = None
    if zk_pairs_for_verify:
        zk_verify = verify_zhukeyun_half(zk_pairs_for_verify, lm=lm)
        if not zk_verify.get("ok"):
            for m in zk_verify.get("mismatch") or []:
                failures.append(
                    f"zhukeyun_verify:{m.get('rt')}/{m.get('date')}:"
                    f"got={m.get('got')} expect={m.get('expect_zhukeyun')}"
                )
                _queue_fail(m.get("rt"), m.get("date"), "zhukeyun",
                            m.get("expect_zhukeyun"), {"error_msg": "verify_mismatch"}, path_queue)
            # drop matching change marks? keep them but overall not ok

    # tiktok after zk so target uses intended final weidian
    if tiktok_sync_enabled(tt_cfg) and tt_items:
        # if zk write failed for a cell, skip tt (would write wrong target)
        failed_zk = {
            (m.split(":")[1], m.split(":")[2]) if False else None
            for m in []
        }
        zk_fail_cells = set()
        for f in failures:
            if f.startswith("zhukeyun_verify:"):
                # zhukeyun_verify:rt/date:
                mid = f.split(":", 1)[1]
                rt_ds = mid.split(":", 1)[0]
                if "/" in rt_ds:
                    a, b = rt_ds.split("/", 1)
                    zk_fail_cells.add((a, b))
            elif f.startswith("zhukeyun:") and not f.startswith("zhukeyun_verify"):
                parts = f.split(":")
                if len(parts) >= 2:
                    # zhukeyun:rt:msg — date unknown, skip all that rt
                    for t in tt_items:
                        if t["rt"] == parts[1]:
                            zk_fail_cells.add((t["rt"], t["date"]))
        tt_pairs = []
        for t in tt_items:
            if (t["rt"], t["date"]) in zk_fail_cells:
                failures.append(f"tiktok_skipped_zk_failed:{t['rt']}/{t['date']}")
                continue
            tt_pairs.append((t["rt"], t["date"], int(t["expect_tiktok"])))
        if tt_pairs:
            tt_res = sync_tiktok_same_as_zhukeyun(tt_pairs, cfg=tt_cfg, verify=True, dry_run=False)
            write_log.append({"kind": "tiktok", **{k: tt_res.get(k) for k in
                             ("ok", "failures", "n_cells", "request_id")}})
            if not tt_res.get("ok"):
                for f in (tt_res.get("failures") or []):
                    failures.append(f"tiktok:{f}")
                for m in (tt_res.get("verify") or {}).get("mismatch") or []:
                    failures.append(
                        f"tiktok_verify:{m.get('rt')}/{m.get('date')}:"
                        f"got={m.get('got')} expect={m.get('expect_tiktok')}"
                    )
                    _queue_fail(m.get("rt"), m.get("date"), "tiktok",
                                m.get("expect_tiktok"), {"error_msg": "verify_mismatch"}, path_queue)
            ok_tt = {(c.get("rt"), c.get("date")) for c in (tt_res.get("verify") or {}).get("cells") or []
                     if c.get("aligned")}
            # if no verify cells (shouldn't), treat write ok at rt level
            for t in tt_items:
                key = (t["rt"], t["date"])
                if key in zk_fail_cells:
                    continue
                if failures and any(t["rt"] in f and t["date"] in f and "tiktok" in f for f in failures):
                    continue
                if ok_tt and key not in ok_tt and (tt_res.get("verify") or {}).get("cells"):
                    continue
                changes.append({
                    "rt": t["rt"], "date": t["date"], "action": "渠道修补·抖音",
                    "P_cur": t.get("got_tiktok"), "P_new": t["expect_tiktok"],
                    "trigger_source": "渠道补偿",
                })
                _queue_clear(t["rt"], t["date"], "tiktok", path_queue)

    return {
        "ok": len(failures) == 0,
        "dry_run": False,
        "n_zk_planned": len(zk_items),
        "n_tt_planned": len(tt_items),
        "n_changes": len(changes),
        "changes": changes,
        "failures": failures,
        "write_log": write_log,
        "verify_zhukeyun": zk_verify,
        "skipped_conflicts": plan.get("skipped_conflicts") or [],
        "skipped_empty_meituan": plan.get("skipped_empty_meituan") or [],
        "already_aligned": plan.get("already_aligned"),
        "request_ids": plan.get("request_ids"),
        "ts": ts,
        "kind": "channel_repair",
    }


def _queue_fail(rt, ds, channel, price, resp, path_queue):
    if not rt or not ds:
        return
    p = path_queue or QUEUE_PATH
    lockp = Path(str(p) + ".lock")
    fh = _acquire(lockp)
    try:
        q = load_queue(p)
        key = _qkey(str(rt), str(ds), channel)
        prev = (q.get("cells") or {}).get(key) or {"attempts": 0}
        prev.update({
            "rt": rt, "date": ds, "channel": channel, "expect": price,
            "error": (resp or {}).get("error_msg"),
            "error_code": (resp or {}).get("error_code"),
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
            "attempts": int(prev.get("attempts") or 0) + 1,
        })
        q.setdefault("cells", {})[key] = prev
        _atomic_write(p, q)
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _queue_clear(rt, ds, channel, path_queue):
    p = path_queue or QUEUE_PATH
    lockp = Path(str(p) + ".lock")
    fh = _acquire(lockp)
    try:
        q = load_queue(p)
        key = _qkey(str(rt), str(ds), channel)
        if key in (q.get("cells") or {}):
            del q["cells"][key]
            _atomic_write(p, q)
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def repair_channels_in_range(
    start: str,
    end: str,
    *,
    lm: list[dict] | None = None,
    dry_run: bool = False,
    path_queue: Path | None = None,
) -> dict:
    """任务公共入口：规划 +（非 dry-run）执行。"""
    lm = lm if lm is not None else load_listing_map()
    plan = plan_channel_repairs(start, end, lm=lm)
    if not plan.get("ok"):
        return {
            "ok": False,
            "kind": "channel_repair",
            "error": plan.get("error"),
            "changes": [],
            "failures": [plan.get("error") or "plan_failed"],
            "n_changes": 0,
            "skipped_conflicts": [],
        }
    if not plan["zk_writes"] and not plan["tt_writes"]:
        return {
            "ok": True,
            "kind": "channel_repair",
            "empty_repair": True,
            "changes": [],
            "failures": [],
            "n_changes": 0,
            "skipped_conflicts": plan.get("skipped_conflicts") or [],
            "skipped_empty_meituan": plan.get("skipped_empty_meituan") or [],
            "already_aligned": plan.get("already_aligned"),
            "request_ids": plan.get("request_ids"),
            "range": [start, end],
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        }
    result = apply_channel_repairs(plan, lm=lm, dry_run=dry_run, path_queue=path_queue)
    result["range"] = [start, end]
    result["empty_repair"] = result.get("n_changes", 0) == 0 and result.get("ok")
    return result
