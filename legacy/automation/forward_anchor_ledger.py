#!/usr/bin/env python3
"""D+1/D+2 固定锚账本：前一日 9 点已落地美团挂牌。

键：(room_type, stay_date)。首次在 9 点窗口官方读回后写入，之后同一入住日
从后天滚到明天不得重置。禁止用夜间/非 9 点现价冒充昨日 9 点锚。
缺锚时调用方必须 fail-closed 跳过近端需求改价，不得用 P_rule 或现价顶替。
"""
from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hostex_pricing_lib import DATA, fetch_calendar, listings_ota_write, load_listing_map, round10

LEDGER_PATH = Path(__file__).resolve().parent / "forward_anchor_ledger.json"
LOCK_PATH = Path(str(LEDGER_PATH) + ".lock")
MORNING_HOUR_LO = 8
MORNING_HOUR_HI = 10
DELTA_MAX_UP_PCT = 0.12
DELTA_MAX_DOWN_PCT = 0.18


def cell_key(rt: str, ds: str) -> str:
    return f"{rt}|{ds}"


def parse_key(key: str) -> tuple[str, str]:
    rt, ds = key.split("|", 1)
    return rt, ds


def is_morning_capture_window(now: datetime) -> bool:
    return MORNING_HOUR_LO <= now.hour <= MORNING_HOUR_HI


def anchor_bounds(P_anchor: int) -> tuple[int, int]:
    """上下限相对固定锚：下修 18%、上修 12%。"""
    lo = int(round10(P_anchor * (1.0 - DELTA_MAX_DOWN_PCT)))
    hi = int(round10(P_anchor * (1.0 + DELTA_MAX_UP_PCT)))
    if hi < lo:
        lo, hi = hi, lo
    return lo, hi


def _empty_ledger() -> dict:
    return {"version": 1, "cells": {}, "captures": []}


def _acquire(lockp: Path):
    lockp.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lockp, "a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def load_ledger(path: Path | None = None) -> dict:
    p = path or LEDGER_PATH
    if not p.exists():
        return _empty_ledger()
    try:
        data = json.loads(p.read_text())
    except Exception:
        return _empty_ledger()
    if not isinstance(data, dict):
        return _empty_ledger()
    data.setdefault("version", 1)
    data.setdefault("cells", {})
    data.setdefault("captures", [])
    if not isinstance(data["cells"], dict):
        data["cells"] = {}
    return data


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


def save_ledger(data: dict, path: Path | None = None) -> None:
    p = path or LEDGER_PATH
    lockp = Path(str(p) + ".lock")
    fh = _acquire(lockp)
    try:
        _atomic_write(p, data)
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def get_anchor(rt: str, ds: str, ledger: dict | None = None,
               path: Path | None = None) -> dict | None:
    led = ledger if ledger is not None else load_ledger(path)
    cell = (led.get("cells") or {}).get(cell_key(rt, ds))
    if not isinstance(cell, dict):
        return None
    if cell.get("anchor") is None:
        return None
    try:
        int(cell["anchor"])
    except (TypeError, ValueError):
        return None
    return cell


def lookup_anchor_price(rt: str, ds: str, ledger: dict | None = None,
                        path: Path | None = None) -> int | None:
    cell = get_anchor(rt, ds, ledger=ledger, path=path)
    return int(cell["anchor"]) if cell else None


def missing_anchor_skip(rt: str, ds: str, dta: int | None = None) -> dict:
    return {
        "rt": rt,
        "date": ds,
        "dta": dta,
        "skip": "missing_yesterday_9am_anchor",
        "reason": "缺前一日9点已落地挂牌锚，fail-closed 跳过近端需求改价；不以规则价或现价顶替",
    }


def record_anchor(
    rt: str,
    ds: str,
    price: int,
    *,
    captured_at: str,
    captured_date: str,
    source: str,
    request_id: str | None = None,
    note: str | None = None,
    path: Path | None = None,
    allow_reset: bool = False,
) -> dict:
    """写入或拒绝重置。默认已有锚则保持原值。"""
    p = path or LEDGER_PATH
    lockp = Path(str(p) + ".lock")
    fh = _acquire(lockp)
    try:
        led = load_ledger(p)
        key = cell_key(rt, ds)
        existing = (led.get("cells") or {}).get(key)
        if existing and existing.get("anchor") is not None and not allow_reset:
            return {
                "ok": True,
                "wrote": False,
                "skipped": "already_set_no_reset",
                "cell": existing,
            }
        cell = {
            "rt": rt,
            "date": ds,
            "anchor": int(price),
            "captured_at": captured_at,
            "captured_date": captured_date,
            "slot": "morning_9am",
            "source": source,
            "request_id": request_id,
            "note": note,
        }
        led.setdefault("cells", {})[key] = cell
        _atomic_write(p, led)
        return {"ok": True, "wrote": True, "skipped": None, "cell": cell}
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def unique_meituan_price(listing_prices: list[int | None]) -> tuple[int | None, str, list[int]]:
    """多 listing 必须同价才算可确定权威价；否则冲突，不能任选或平均。"""
    vals = [int(p) for p in listing_prices if p is not None]
    if not vals:
        return None, "meituan_empty", []
    uniq = sorted(set(vals))
    if len(uniq) > 1:
        return None, "meituan_listing_conflict", uniq
    return uniq[0], "unique_agreed_price", uniq


def fetch_meituan_prices_by_cell(
    start: str,
    end: str,
    lm: list[dict] | None = None,
) -> dict[str, Any]:
    """只读官方美团日历。返回 (rt, date) -> listing 价列表，及 request_id。"""
    lm = lm if lm is not None else load_listing_map()
    mt = [x for x in lm if x.get("channel_type") == "meituan_hotel"]
    cal = fetch_calendar(mt, start, end)
    id2 = {x["listing_id"]: x for x in mt}
    by_cell: dict[tuple[str, str], list[dict]] = {}
    for L in (cal.get("data") or {}).get("listings") or []:
        meta = id2.get(L.get("listing_id"))
        if not meta:
            continue
        rt = meta["room_type"]
        for day in L.get("calendar") or []:
            ds = day.get("date")
            if not ds:
                continue
            by_cell.setdefault((rt, ds), []).append({
                "listing_id": L.get("listing_id"),
                "price": day.get("price"),
                "inventory": day.get("inventory"),
            })
    return {
        "ok": cal.get("error_code") == 200,
        "error_code": cal.get("error_code"),
        "error_msg": cal.get("error_msg"),
        "request_id": cal.get("request_id"),
        "by_cell": by_cell,
    }


def capture_morning_anchors(
    *,
    now: datetime,
    dates: list[str],
    lm: list[dict] | None = None,
    path: Path | None = None,
    force: bool = False,
) -> dict:
    """仅在 9 点窗口、官方读回成功后写入尚不存在的锚。未改价的格也记录真实读回价。

    force=False 时：非 8–10 点拒绝写入（防止夜间价冒充 9 点锚）。
    已存在的入住日锚不重置。
    """
    ts = now.strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")
    today = now.strftime("%Y-%m-%d")
    if not dates:
        return {"ok": True, "captured": 0, "skipped_existing": 0, "conflicts": [],
                "reason": "no_dates"}
    if not force and not is_morning_capture_window(now):
        return {
            "ok": False,
            "captured": 0,
            "skipped_existing": 0,
            "conflicts": [],
            "reason": "not_morning_9am_window",
            "note": "拒绝用非 9 点窗口现价写入锚账本",
            "hour": now.hour,
            "ts": ts,
        }
    start, end = min(dates), max(dates)
    fetched = fetch_meituan_prices_by_cell(start, end, lm=lm)
    if not fetched.get("ok"):
        return {
            "ok": False,
            "captured": 0,
            "skipped_existing": 0,
            "conflicts": [],
            "reason": "calendar_fetch_failed",
            "error_code": fetched.get("error_code"),
            "request_id": fetched.get("request_id"),
            "ts": ts,
        }
    captured = []
    skipped_existing = []
    conflicts = []
    empties = []
    for ds in dates:
        # collect room types from calendar
        rts = sorted({rt for (rt, d) in fetched["by_cell"] if d == ds})
        for rt in rts:
            listings = fetched["by_cell"].get((rt, ds)) or []
            price, status, vals = unique_meituan_price([x.get("price") for x in listings])
            if status == "meituan_listing_conflict":
                conflicts.append({"rt": rt, "date": ds, "prices": vals, "listings": listings})
                continue
            if price is None:
                empties.append({"rt": rt, "date": ds})
                continue
            res = record_anchor(
                rt, ds, int(price),
                captured_at=ts,
                captured_date=today,
                source="official_meituan_calendar_readback_after_morning_landing",
                request_id=fetched.get("request_id"),
                note="未改价亦记录 9 点官方读回真值",
                path=path,
            )
            if res.get("wrote"):
                captured.append(res["cell"])
            else:
                skipped_existing.append({"rt": rt, "date": ds, "existing": res.get("cell")})
    return {
        "ok": True,
        "captured": len(captured),
        "skipped_existing": len(skipped_existing),
        "n_conflicts": len(conflicts),
        "n_empty": len(empties),
        "cells": captured,
        "conflicts": conflicts,
        "empties": empties,
        "request_id": fetched.get("request_id"),
        "ts": ts,
        "dates": dates,
    }


def restore_from_evidence(
    entries: list[dict],
    *,
    path: Path | None = None,
) -> dict:
    """用带时点的证据恢复历史锚。每条须含 rt/date/anchor/captured_at/source。不覆盖已有锚。"""
    wrote = []
    skipped = []
    rejected = []
    for e in entries:
        rt, ds, src = e.get("rt"), e.get("date"), e.get("source")
        cap_at = e.get("captured_at")
        try:
            price = int(e["anchor"])
        except (KeyError, TypeError, ValueError):
            rejected.append({**e, "reason": "invalid_anchor"})
            continue
        if not (rt and ds and src and cap_at):
            rejected.append({**e, "reason": "incomplete_evidence"})
            continue
        # 证据时点必须落在某日 8–10 点（Asia/Shanghai 字面）
        try:
            raw = str(cap_at).replace(" Asia/Shanghai", "").replace(" CST", "")
            dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            rejected.append({**e, "reason": "unparseable_captured_at"})
            continue
        if not is_morning_capture_window(dt):
            rejected.append({**e, "reason": "evidence_not_in_9am_window", "hour": dt.hour})
            continue
        res = record_anchor(
            str(rt), str(ds), price,
            captured_at=str(cap_at),
            captured_date=dt.strftime("%Y-%m-%d"),
            source=str(src),
            request_id=e.get("request_id"),
            note=e.get("note"),
            path=path,
        )
        if res.get("wrote"):
            wrote.append(res["cell"])
        else:
            skipped.append({"rt": rt, "date": ds, "reason": res.get("skipped")})
    return {
        "ok": len(rejected) == 0,
        "wrote": len(wrote),
        "skipped_existing": len(skipped),
        "rejected": rejected,
        "cells": wrote,
    }


def morning_dates(today: datetime | None = None) -> tuple[str, str]:
    td = (today or datetime.now()).date() if not isinstance(today, datetime) else today.date()
    d1 = (td + timedelta(days=1)).strftime("%Y-%m-%d")
    d2 = (td + timedelta(days=2)).strftime("%Y-%m-%d")
    return d1, d2
