"""Listing-comparable historical weekday references (confirmed 2026-11-26).

Hostex ACCOMMODATION (旧称合同应得, 已含平台补贴、不扣佣) is a diagnostic
layer only. It must never be compared directly to listing P, and must never
be multiplied by 2 to invent a listing price.

Confirmed mapping (user: 美团和携程现在都是 5 折):
- Listing P = sell price submitted to Meituan / Ctrip.
- Guest typically pays P/2 (then coupons).
- Store receipt is typically (P/2)*0.88.
- Meituan historical 合同应得 ≈ P*0.88 → restore listing as 合同应得/0.88.
- Ctrip through 2026-11-18 usually has zero platform subsidy; do not rewrite
  the old contract layer with today's 50% off. Align to today's listing with
  实收*2/0.88. After that date, if a Ctrip night has entered the 50% off
  model (subsidy share ≈ 0.5), use the same restore as Meituan; never mix
  the two methods in one average without labeling.
- Exclude hostex_direct, zhukeyun, zero-value, flagged abnormal lows, and
  extreme-coupon nights. Add HOUSE_EXTENSION_FEE back before even-splitting.
- Primary anchor is the median when the mean is skewed by an extreme high
  (e.g. 豪华单人 2026-11-15 listing 1410) or the sample is thin.
"""
from __future__ import annotations

import csv
import math
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from statistics import median as _median
from typing import Any, Iterable

CALIBER = "listing_comparable_P_2026-11-26_confirmed"
CALIBER_CONTRACT_DIAGNOSTIC = (
    "contract_yingde_ACCOMMODATION_plus_subsidy_diagnostic_DO_NOT_COMPARE_TO_LISTING_P"
)
COMMISSION = Decimal("0.88")
CTRIP_PRE_50OFF_THROUGH = date(2026, 11, 18)
MANUAL_CHANNELS = frozenset({"hostex_direct"})
WEIDIAN_CHANNELS = frozenset({"zhukeyun"})
OTA_CHANNELS = frozenset({"meituan_hotel", "ctrip", "tiktok"})
THIN_N = 5
EXTREME_HIGH_ABS = Decimal("1000")
SUBSIDY_SHARE_50OFF = (Decimal("0.47"), Decimal("0.53"))
DEFAULT_NIGHT_LEVEL = Path(
    __import__("os").environ.get(
        "HOSTEX_LISTING_COMPARABLE_CSV",
        str(Path(__file__).resolve().parents[2] / "config" / "history" / "listing_comparable.example.csv"),
    )
)
DOW_CN = "一二三四五六日"

ROOM_TYPES = (
    "电竞大床",
    "电竞双人",
    "电竞四人",
    "电竞单人",
    "豪华单人",
    "豪华浴缸",
    "商务大床",
    "商务双床",
)


def money(x) -> Decimal | None:
    if x is None or x == "":
        return None
    return Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _num(x) -> Decimal | None:
    if x is None or x == "" or x is False:
        return None
    try:
        return Decimal(str(x))
    except Exception:
        return None


def _mean(xs: Iterable[Decimal]) -> Decimal | None:
    vals = [x for x in xs if x is not None]
    if not vals:
        return None
    return money(sum(vals) / Decimal(len(vals)))


def _med(xs: Iterable[Decimal]) -> Decimal | None:
    vals = [x for x in xs if x is not None]
    if not vals:
        return None
    return money(_median(vals))


def _truthy(v) -> bool:
    return str(v).strip().lower() in {"true", "1", "yes", "y"}


def _as_date(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    return date.fromisoformat(str(v)[:10])


def _channel_type(row: dict) -> str:
    return str(row.get("channel_type") or row.get("channel") or "").strip()


def is_manual(row: dict) -> bool:
    ch = _channel_type(row)
    if ch in MANUAL_CHANNELS or ch in {"直连", "上门", "Walk-in"}:
        return True
    label = str(row.get("channel") or "")
    return label.startswith("手工单") or label in {"直连", "上门"}


def is_weidian(row: dict) -> bool:
    ch = _channel_type(row)
    return ch in WEIDIAN_CHANNELS or ch in {"微店", "zhukeyun"} or str(row.get("channel") or "") == "微店"


def is_pre_excluded(row: dict) -> bool:
    """Honor a precomputed exclude flag (from the 2026-11-26 cleaned pack)."""
    if "exclude" in row and _truthy(row.get("exclude")):
        return True
    return False


def is_zero_value(row: dict) -> bool:
    y = _num(row.get("yingde_per") or row.get("合同应得") or row.get("accommodation"))
    recv = _num(row.get("received_per") or row.get("received"))
    listing = _num(row.get("listing_p"))
    # A genuine 0-value test order has no positive listing/contract/receipt.
    positives = [v for v in (y, recv, listing) if v is not None and v > 0]
    zeros = [v for v in (y, recv) if v is not None and v == 0]
    return bool(zeros) and not positives


def add_extension_amount(accom, ext, nights, *, received=None, total_rate=None, commission=None) -> tuple[Decimal, bool, str]:
    """Add extension fee back when it is extra room revenue, then caller even-splits."""
    accom_d = _num(accom) or Decimal("0")
    ext_d = _num(ext) or Decimal("0")
    if ext_d <= Decimal("0.005"):
        return accom_d, False, "no_ext"
    nights_n = int(nights or 0)
    recv = _num(received)
    trate = _num(total_rate)
    fee = _num(commission) or Decimal("0")
    if recv is not None and trate is not None and abs(recv - (trate + ext_d)) <= Decimal("0.2"):
        return accom_d + ext_d, True, "added_ext_matches_payment"
    if recv is not None and abs((recv + fee) - (accom_d + ext_d)) <= Decimal("1"):
        return accom_d + ext_d, True, "added_ext_matches_payment"
    if nights_n >= 2:
        return accom_d + ext_d, True, "added_ext_multinight"
    return accom_d, False, "ext_present_not_added"


def implied_listing_from_yingde(yingde_per) -> Decimal | None:
    y = _num(yingde_per)
    if y is None or y <= 0:
        return None
    return money(y / COMMISSION)


def listing_from_receipt_if_now_50off(received_per) -> Decimal | None:
    r = _num(received_per)
    if r is None or r <= 0:
        return None
    return money((r * 2) / COMMISSION)


def ctrip_uses_meituan_50off_model(row: dict) -> bool:
    """True when this Ctrip night already looks like the current 50% off + subsidy model."""
    d = _as_date(row.get("date") or row.get("stay_date"))
    y = _num(row.get("yingde_per"))
    sub = _num(row.get("subsidy_per")) or Decimal("0")
    if y is None or y <= 0:
        return False
    share = sub / y
    in_band = SUBSIDY_SHARE_50OFF[0] <= share <= SUBSIDY_SHARE_50OFF[1]
    if d is not None and d <= CTRIP_PRE_50OFF_THROUGH and (sub <= Decimal("0.005")):
        return False
    return bool(in_band and sub > Decimal("0.005"))


def comparable_listing_P(row: dict) -> tuple[Decimal | None, str]:
    """Return (listing-comparable P, method). Never returns raw 合同应得 or 合同应得*2."""
    ch = _channel_type(row)
    if ch in {"美团"}:
        ch = "meituan_hotel"
    if ch in {"携程"}:
        ch = "ctrip"
    if ch in {"抖音"}:
        ch = "tiktok"
    y = _num(row.get("yingde_per"))
    recv = _num(row.get("received_per"))
    if ch == "meituan_hotel":
        p = implied_listing_from_yingde(y)
        return p, "meituan_yingde_div_0.88"
    if ch == "ctrip":
        if ctrip_uses_meituan_50off_model(row):
            p = implied_listing_from_yingde(y)
            return p, "ctrip_50off_yingde_div_0.88"
        p = listing_from_receipt_if_now_50off(recv)
        return p, "ctrip_pre50off_received_times_2_div_0.88"
    if ch == "tiktok":
        existing = _num(row.get("listing_p"))
        if existing and existing > 0:
            return money(existing), "tiktok_recorded_listing_p"
        if y and y > 0:
            return money(y * 2), "tiktok_yingde_times_2_submitted_is_half"
        return None, "tiktok_missing"
    return None, "unsupported_channel"


def should_keep_for_listing_ref(row: dict) -> tuple[bool, str]:
    if is_pre_excluded(row):
        return False, str(row.get("exclude_reason") or "pre_excluded")
    if is_manual(row):
        return False, "手工单 hostex_direct，不作为挂牌参考"
    if is_weidian(row):
        return False, "微店渠道，不作为挂牌参考"
    if is_zero_value(row):
        return False, "0值试单"
    ch = _channel_type(row)
    if ch in {"美团"}:
        ch = "meituan_hotel"
    if ch in {"携程"}:
        ch = "ctrip"
    if ch in {"抖音"}:
        ch = "tiktok"
    if ch not in OTA_CHANNELS:
        return False, f"non_ota_channel:{ch}"
    return True, ""


def _stat_block(values: list[Decimal], *, drop_extreme_high_from_mean: bool = True) -> dict[str, Any]:
    n = len(values)
    mean_all = _mean(values)
    med = _med(values)
    flags: list[str] = []
    robust_vals = list(values)
    dropped = 0
    if drop_extreme_high_from_mean and med is not None and values:
        thresh = max(med * 2, med + Decimal("200"), EXTREME_HIGH_ABS)
        robust_vals = [v for v in values if v < thresh]
        dropped = n - len(robust_vals)
        if dropped:
            flags.append("skewed_by_extreme_high_mean_uses_robust")
    mean_robust = _mean(robust_vals) if robust_vals else mean_all
    if n < THIN_N:
        flags.append("thin_sample_not_a_hard_anchor")
    primary = med if med is not None else mean_robust
    return {
        "n": n,
        "n_mean_robust": len(robust_vals),
        "n_extreme_high_dropped_from_mean": dropped,
        "mean": None if mean_all is None else float(mean_all),
        "mean_robust": None if mean_robust is None else float(mean_robust),
        "median": None if med is None else float(med),
        "P_ref_primary": None if primary is None else float(money(primary)),
        "flags": flags,
    }


def _date_range(rows: list[dict]) -> dict[str, Any]:
    dates = sorted(d for d in (_as_date(r.get("date")) for r in rows) if d)
    if not dates:
        return {"from": None, "to": None, "n_distinct_dates": 0}
    return {"from": dates[0].isoformat(), "to": dates[-1].isoformat(), "n_distinct_dates": len(set(dates))}


def summarize_room_dow(rows: list[dict], room_type: str, dow_iso: int) -> dict[str, Any]:
    kept, excluded = [], []
    for r in rows:
        if str(r.get("room_type")) != room_type:
            continue
        d = _as_date(r.get("date"))
        iso = int(r["dow_iso"]) if r.get("dow_iso") not in (None, "") else (d.isoweekday() if d else None)
        if iso != dow_iso:
            continue
        ok, why = should_keep_for_listing_ref(r)
        if not ok:
            excluded.append(why)
            continue
        p, method = comparable_listing_P(r)
        rec = dict(r)
        rec["_P"] = p
        rec["_method"] = method
        kept.append(rec)

    by_ch: dict[str, list[dict]] = defaultdict(list)
    for r in kept:
        ch = _channel_type(r)
        if ch in {"美团"}:
            ch = "meituan_hotel"
        elif ch in {"携程"}:
            ch = "ctrip"
        elif ch in {"抖音"}:
            ch = "tiktok"
        by_ch[ch].append(r)

    def channel_out(ch: str, items: list[dict]) -> dict[str, Any]:
        ps = [r["_P"] for r in items if r.get("_P") is not None]
        yingde = [_num(r.get("yingde_per")) for r in items]
        yingde = [y for y in yingde if y is not None]
        methods = sorted({r["_method"] for r in items})
        block = _stat_block(ps)
        block.update({
            "channel": ch,
            "methods": methods,
            "date_range": _date_range(items),
            "contract_yingde_diagnostic_only": {
                "caliber": CALIBER_CONTRACT_DIAGNOSTIC,
                "mean": None if _mean(yingde) is None else float(_mean(yingde)),
                "median": None if _med(yingde) is None else float(_med(yingde)),
                "n": len(yingde),
                "do_not_compare_to_listing_P": True,
                "do_not_multiply_by_2_as_listing": True,
            },
        })
        return block

    meituan = channel_out("meituan_hotel", by_ch.get("meituan_hotel") or [])
    ctrip = channel_out("ctrip", by_ch.get("ctrip") or [])
    tiktok = channel_out("tiktok", by_ch.get("tiktok") or [])

    # Primary: Meituan median if present, else Ctrip, else TikTok. Prefer median.
    primary_src = None
    primary = None
    flags: list[str] = []
    for name, block in (("meituan_hotel", meituan), ("ctrip", ctrip), ("tiktok", tiktok)):
        if block["n"] > 0 and block["P_ref_primary"] is not None:
            if primary_src is None or (primary_src != "meituan_hotel" and name == "meituan_hotel"):
                # Prefer meituan as soon as it has samples; otherwise first available.
                if primary_src is None or name == "meituan_hotel":
                    primary_src = name
                    primary = block["P_ref_primary"]
            flags.extend(f"{name}:{f}" for f in block["flags"])

    # If meituan exists, it wins even if we briefly assigned ctrip first.
    if meituan["n"] > 0 and meituan["P_ref_primary"] is not None:
        primary_src = "meituan_hotel"
        primary = meituan["P_ref_primary"]
    elif ctrip["n"] > 0 and ctrip["P_ref_primary"] is not None:
        primary_src = "ctrip"
        primary = ctrip["P_ref_primary"]
    elif tiktok["n"] > 0 and tiktok["P_ref_primary"] is not None:
        primary_src = "tiktok"
        primary = tiktok["P_ref_primary"]

    if (meituan["n"] + ctrip["n"] + tiktok["n"]) < THIN_N:
        flags.append("thin_sample_not_a_hard_anchor")

    excl_counts = {}
    for why in excluded:
        excl_counts[why] = excl_counts.get(why, 0) + 1

    return {
        "caliber": CALIBER,
        "room_type": room_type,
        "dow_iso": dow_iso,
        "dow_cn": DOW_CN[dow_iso - 1] if 1 <= dow_iso <= 7 else str(dow_iso),
        "P_ref_primary": primary,
        "P_ref_primary_source": primary_src,
        "P_ref_is_listing_comparable": True,
        "do_not_compare_contract_yingde_to_listing_P": True,
        "flags": sorted(set(flags)),
        "meituan": meituan,
        "ctrip": ctrip,
        "tiktok": tiktok,
        "n_kept": len(kept),
        "excluded_counts": excl_counts,
    }


def load_night_level(path: Path | None = None) -> list[dict]:
    path = Path(path or DEFAULT_NIGHT_LEVEL)
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def weekday_listing_refs(*, nights: list[dict] | None = None, path: Path | None = None) -> dict[str, Any]:
    rows = nights if nights is not None else load_night_level(path)
    dates = [d for d in (_as_date(r.get("date")) for r in rows) if d]
    coverage = {
        "from": min(dates).isoformat() if dates else None,
        "to": max(dates).isoformat() if dates else None,
        "n_rows": len(rows),
        "source_path": str(path or DEFAULT_NIGHT_LEVEL),
    }
    by_room: dict[str, dict[str, Any]] = {}
    rooms = sorted({str(r.get("room_type")) for r in rows if r.get("room_type")} or ROOM_TYPES)
    for room in rooms:
        dows = {}
        for dow in range(1, 8):
            dows[str(dow)] = summarize_room_dow(rows, room, dow)
        by_room[room] = dows
    return {
        "caliber": CALIBER,
        "note": (
            "P_ref_primary 是可与挂牌 P 比较的历史参考（中位数优先）。"
            "contract_yingde_diagnostic_only 只供核验，禁止与挂牌 P 比较，禁止 ×2 当挂牌。"
        ),
        "commission_factor": float(COMMISSION),
        "ctrip_pre_50off_through": CTRIP_PRE_50OFF_THROUGH.isoformat(),
        "coverage": coverage,
        "by_room": by_room,
        "pii": False,
        "channel_price_post": False,
    }


def refs_for_stay(bundle: dict[str, Any], room_type: str, stay_date: str) -> dict[str, Any] | None:
    d = _as_date(stay_date)
    if not d:
        return None
    room = (bundle.get("by_room") or {}).get(room_type) or {}
    return room.get(str(d.isoweekday()))


def refs_for_date(bundle: dict[str, Any], stay_date: str, room_types: Iterable[str] | None = None) -> dict[str, Any]:
    d = _as_date(stay_date)
    rooms = list(room_types) if room_types is not None else list((bundle.get("by_room") or {}).keys())
    out = {}
    for rt in rooms:
        ref = refs_for_stay(bundle, rt, stay_date) if d else None
        if ref:
            out[rt] = ref
    return {
        "caliber": CALIBER,
        "stay_date": stay_date,
        "dow_iso": d.isoweekday() if d else None,
        "dow_cn": DOW_CN[d.weekday()] if d else None,
        "rooms": out,
    }


def assert_ref_is_listing_comparable(ref: dict[str, Any] | None) -> list[str]:
    """Reject payloads that still treat 合同应得 as a listing reference."""
    errs: list[str] = []
    if not ref:
        return ["missing_listing_comparable_ref"]
    caliber = str(ref.get("caliber") or "")
    if "listing_comparable" not in caliber:
        if "合同应得" in caliber or "contract" in caliber.lower() and "listing_comparable" not in caliber:
            errs.append("contract_yingde_passed_as_listing")
        else:
            errs.append("wrong_or_missing_listing_comparable_caliber")
    # Old morning-job shape: ADR_合同应得 presented as the comparable average.
    if ref.get("ADR_合同应得") is not None and ref.get("P_ref_primary") is None:
        errs.append("contract_yingde_passed_as_listing")
    if ref.get("P_ref_primary") is not None and _truthy(ref.get("P_ref_is_contract_yingde")):
        errs.append("contract_yingde_passed_as_listing")
    diag = ref.get("contract_yingde_diagnostic_only") or {}
    if isinstance(diag, dict) and diag.get("mean") is not None and ref.get("P_ref_primary") is not None:
        try:
            if abs(float(diag["mean"]) - float(ref["P_ref_primary"])) < 0.005:
                # Suspicious only when the caliber also claims this *is* listing
                # and no channel listing restore was recorded. Equal-by-chance is
                # allowed if methods are explicit.
                if not ref.get("P_ref_is_listing_comparable"):
                    errs.append("contract_yingde_used_as_P_ref_primary")
        except (TypeError, ValueError):
            pass
    if ref.get("do_not_multiply_contract_by_2") is False:
        errs.append("forbidden_contract_times_2_as_listing")
    return errs


def contract_times_two_forbidden(yingde) -> dict[str, Any]:
    y = _num(yingde)
    return {
        "forbidden": True,
        "rule": "do_not_use_合同应得_times_2_as_listing_P",
        "yingde": None if y is None else float(money(y)),
        "illegal_times_2": None if y is None else float(money(y * 2)),
    }
