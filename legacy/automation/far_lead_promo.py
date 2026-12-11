#!/usr/bin/env python3
"""D+3～7 促远量（far lead promo）。

冲月页草案落地：在 v2 P_rule 之上叠促远负向，吃掉 DTA3–6 的 f_lead=1.04，
再按 reasoning_overlay 同款规则带 [-18%,+12%] 裁剪，夹 SOFT_FLOOR_TODAY。
不改 same_day D+0；不扩大 3%/12%/18% 限幅。

触发（须同时）：
  - dta ∈ [3, 7]
  - ρ≥0.75；弱房型（商务双床、豪华浴缸、电竞四人、电竞单人）可 ρ≥0.5
  - 入住日非法定节假日（中国；见 CN_LEGAL_HOLIDAYS）
  - 全店当日预测 Occ < 0.65（Occ = 1 - sum(rem)/24，与 same_day 一致）

幅度：
  - 默认 −6%；弱房型 −8%；电竞大床/电竞双人 −4%
  - DTA3–6：提案基价 ≈ P_rule/1.04（规则价路径剥掉 f_lead 溢价）；DTA7 不剥
  - 相对原 P_rule 裁到 [-18%,+12%]（复用 rule_band_bounds，不叠第二层 reasoning delta）
  - 相对现美团挂牌 |Δ|≥3% 才进写候选

禁区 / 跳过：
  - dta<3；法定节假日；ρ≤0.25
  - 邻日同房型相对差 >10%（优先跳过，与预览页一致）
  - 跌破地板抬回后无有效下调
  - 同一 (date,rt) 24h 内不重复下调；禁止连续 3 刀

状态：far_promo_state.json（dry-run 不写）。
保护：促远成功落地后 24h 内，常规小时扫/周更不得无故把同一格抬回旧规则/推理价。
键=(入住日,房型,原落地时间,原落地价)，不按日期滚动重置；以当前时间过期。
稀缺/安全地板/外部人工已改价优先；已被抬回的格子只按现价对齐状态，不自动再降或改回历史价。

"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hostex_pricing_lib import round10
from reasoning_overlay import (
    DELTA_MIN_PCT,
    rule_band_bounds,
)
from same_day_reprice import SOFT_FLOOR_TODAY

STATE_PATH = Path(__file__).resolve().parent / "far_promo_state.json"

# 弱房型：ρ 门槛放宽到 0.5，促远 −8%
WEAK_RTS = frozenset({"商务双床", "豪华浴缸", "电竞四人", "电竞单人"})
# 护价型：促远 −4%
GUARD_RTS = frozenset({"电竞大床", "电竞双人"})

DTA_LO, DTA_HI = 3, 7
RHO_DEFAULT = 0.75
RHO_WEAK = 0.5
RHO_BAN_FULL = 0.25  # 将满只涨不促
OCC_MAX = 0.65
NEIGHBOR_GAP_PCT = 0.10  # 相对差 >10% 跳过
LIVE_MIN_PCT = DELTA_MIN_PCT  # 相对现挂牌 |Δ|≥3%
MAX_CONSECUTIVE_DOWNS = 2  # 已连续 2 刀则禁止第 3 刀
COOLDOWN_HOURS = 24
PROTECT_HOURS = 24  # 常规扫描抬回保护，与下调冷却同一窗口
PROTECT_PRICE_TOL = 10  # 与小时扫价差门槛一致；现价偏离落地价超过此值视为外部/已被覆盖
SCARCITY_RHO_ALLOW_UP = 0.25  # ρ≤0.25（将满）允许常规上涨
HOTEL_CAP = 24

# 中国法定节假日（含调休常见连休日）。至少覆盖国庆/中秋等；
# 未列出的年份请在 README 增补。周末本身不在此集合（促远量不禁周末）。
CN_LEGAL_HOLIDAYS = frozenset({
    # 2025
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31",
    "2025-02-01", "2025-02-02", "2025-02-03", "2025-02-04",
    "2025-04-04", "2025-04-05", "2025-04-06",
    "2025-05-01", "2025-05-02", "2025-05-03", "2025-05-04", "2025-05-05",
    "2025-05-31", "2025-06-01", "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-04",
    "2025-10-05", "2025-10-06", "2025-10-07", "2025-10-08",  # 国庆+中秋
    # 2026
    "2026-01-01", "2026-01-02", "2026-01-03",
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-02-19", "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
    "2026-04-04", "2026-04-05", "2026-04-06",
    "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    "2026-06-19", "2026-06-20", "2026-06-21",
    "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
    "2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08",  # 国庆+中秋(10/6)
})


def is_cn_legal_holiday(ds: str) -> bool:
    return ds in CN_LEGAL_HOLIDAYS


def promo_pct_for_rt(rt: str) -> float:
    if rt in WEAK_RTS:
        return -0.08
    if rt in GUARD_RTS:
        return -0.04
    return -0.06


def rho_trigger_threshold(rt: str) -> float:
    return RHO_WEAK if rt in WEAK_RTS else RHO_DEFAULT


def hotel_occ(avail: dict[str, dict[str, int]], caps: dict[str, int], ds: str) -> float:
    """全店预测 Occ = 1 - sum(rem)/24（与 same_day sold/24 一致）。"""
    rem_sum = 0
    for rt, cap in caps.items():
        rem_sum += int((avail.get(rt) or {}).get(ds, cap))
    total = sum(caps.values()) or HOTEL_CAP
    return 1.0 - (rem_sum / float(total))


def load_state(path: Path | None = None) -> dict:
    p = path or STATE_PATH
    if not p.exists():
        return {"cells": {}, "version": 1}
    try:
        data = json.loads(p.read_text())
    except Exception:
        return {"cells": {}, "version": 1}
    if not isinstance(data, dict):
        return {"cells": {}, "version": 1}
    data.setdefault("cells", {})
    return data


def _state_lock_path(path: Path) -> Path:
    return Path(str(path) + ".lock")


def _atomic_write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_state(state: dict, path: Path | None = None) -> None:
    """原子落盘 + 文件锁，避免小时扫与监管进程并发写坏状态。"""
    p = path or STATE_PATH
    p = Path(p)
    lockp = _state_lock_path(p)
    lockp.parent.mkdir(parents=True, exist_ok=True)
    with open(lockp, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            _atomic_write_json(p, state)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _fmt_ts(now: datetime) -> str:
    return now.strftime("%Y-%m-%d %H:%M:%S")


def migrate_landing_fields(st: dict) -> dict:
    """补齐保护键字段；不改写已有 landed_at/landed_price（禁止滚动重置）。"""
    if not isinstance(st, dict):
        return {}
    if st.get("landed_at") in (None, "") and st.get("last_down_ts"):
        st["landed_at"] = st["last_down_ts"]
    if st.get("landed_price") is None and st.get("last_price") is not None:
        st["landed_price"] = st["last_price"]
    return st


def split_cell_key(key: str) -> tuple[str, str] | None:
    if not key or "|" not in key:
        return None
    ds, rt = key.split("|", 1)
    if not ds or not rt:
        return None
    return ds, rt


def promo_protection(rt: str, ds: str, state: dict, now: datetime) -> dict[str, Any]:
    """读取一格促远保护状态。过期用当前时间判断。"""
    cells = (state or {}).get("cells") or {}
    st = migrate_landing_fields(dict(cells.get(_cell_key(ds, rt)) or {}))
    landed_at = st.get("landed_at")
    landed_price = st.get("landed_price")
    ts = _parse_ts(landed_at)
    out = {
        "active": False,
        "expired": False,
        "has_landing": bool(ts is not None and landed_price is not None),
        "landed_at": landed_at,
        "landed_price": landed_price,
        "superseded": bool(st.get("superseded")),
        "cell": st,
        "reason": "无促远落地记录",
    }
    if ts is None or landed_price is None:
        return out
    if (now - ts) >= timedelta(hours=PROTECT_HOURS):
        out["expired"] = True
        out["reason"] = f"保护已过期({landed_at})"
        return out
    out["active"] = True
    out["reason"] = f"促远保护有效({landed_at} @ {landed_price})"
    return out


def align_promo_state_to_live(
    state: dict,
    live_price: dict[tuple[str, str], float],
    now: datetime,
) -> dict:
    """现价已偏离原落地价时，只对齐状态、不产生写价。不改保护键。"""
    cells = state.setdefault("cells", {})
    n_aligned = 0
    for key, raw in list(cells.items()):
        parsed = split_cell_key(key)
        if not parsed:
            continue
        ds, rt = parsed
        st = migrate_landing_fields(raw if isinstance(raw, dict) else {})
        cells[key] = st
        landed = st.get("landed_price")
        live = live_price.get((rt, ds))
        if landed is None or live is None:
            continue
        if abs(float(live) - float(landed)) <= PROTECT_PRICE_TOL:
            continue
        st["live_aligned"] = int(round(float(live)))
        st["aligned_at"] = _fmt_ts(now)
        st["superseded"] = True
        st["supersede_reason"] = "live_diverged_from_landed_price"
        n_aligned += 1
    state["align_meta"] = {
        "ts": _fmt_ts(now),
        "n_aligned": n_aligned,
    }
    return state


def should_block_regular_write(
    *,
    rt: str,
    ds: str,
    live: float | None,
    p_target: int | None,
    rem: int | None,
    cap: int | None,
    state: dict,
    now: datetime,
) -> dict[str, Any]:
    """常规小时扫/周更是否应跳过本格。

    返回 block=True 表示不得写入。稀缺上涨、安全地板抬升放行；
    现价已偏离落地价时禁止再降回促销价或抬回历史规则价。
    """
    prot = promo_protection(rt, ds, state, now)
    base = {
        "block": False,
        "reason": prot.get("reason"),
        "protection": prot,
    }
    if not prot.get("active"):
        return base

    floor = int(SOFT_FLOOR_TODAY.get(rt, 0) or 0)
    if (
        floor
        and live is not None
        and p_target is not None
        and float(live) < floor
        and int(p_target) >= floor
    ):
        base["reason"] = f"安全地板放行({int(live)}<{floor}→{int(p_target)})"
        return base

    if cap and rem is not None and cap > 0:
        rho = float(rem) / float(cap)
        if (
            rho <= SCARCITY_RHO_ALLOW_UP
            and live is not None
            and p_target is not None
            and int(p_target) > float(live)
        ):
            base["reason"] = f"稀缺放行(ρ={rho:.2f}≤{SCARCITY_RHO_ALLOW_UP})"
            return base

    landed = prot.get("landed_price")
    if live is not None and landed is not None and abs(float(live) - float(landed)) > PROTECT_PRICE_TOL:
        # 已被小时扫抬回或人工改价：只对齐，不写
        base["block"] = True
        base["reason"] = (
            f"促远后现价已偏离落地价({int(landed)}→{int(live)})，按现价对齐、不回写"
        )
        return base

    if live is not None and p_target is not None and int(p_target) > float(live):
        base["block"] = True
        base["reason"] = (
            f"促远保护拦截抬回({int(live)}→{int(p_target)}，落地{landed}@{prot.get('landed_at')})"
        )
        return base

    base["reason"] = "促远保护中但本次非抬回，不拦截"
    return base


def _cell_key(ds: str, rt: str) -> str:
    return f"{ds}|{rt}"


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S Asia/Shanghai"):
        try:
            return datetime.strptime(ts.replace(" Asia/Shanghai", ""), fmt.replace(" Asia/Shanghai", ""))
        except ValueError:
            continue
    return None


def compute_p_promo(P_rule: int, dta: int, rt: str) -> tuple[int, dict]:
    """规则价路径：DTA3–6 剥 f_lead=1.04，再叠促远负向，裁规则带、夹地板。

    注释：触发时视同忽略 f_lead 在 DTA3–6 的 1.04（至少吃掉该溢价）。
    DTA7 的 lead=0.98 不剥。裁剪带与 overlay_for_forward_cell / rule_band_bounds
    一致（相对**原** P_rule [-18%,+12%]）；不把 promo 再送进
    compute_reasoning_delta_pct，避免与促远定向信号双重叠加。
    """
    meta: dict[str, Any] = {
        "P_rule": int(P_rule),
        "dta": int(dta),
        "promo_pct": promo_pct_for_rt(rt),
        "peeled_f_lead": False,
    }
    base = float(P_rule)
    if 3 <= int(dta) <= 6:
        # 剥掉 compute_forward_price 内 f_lead_raw∈[3,6]=1.04
        base = float(P_rule) / 1.04
        meta["peeled_f_lead"] = True
        meta["P_peeled"] = round(base, 2)
    raw = int(round10(base * (1.0 + meta["promo_pct"])))
    meta["P_raw"] = raw
    lo, hi = rule_band_bounds(P_rule)
    clipped = max(lo, min(hi, raw))
    meta["band"] = [lo, hi]
    meta["clipped_to_band"] = clipped != raw
    floor = int(SOFT_FLOOR_TODAY.get(rt, 0) or 0)
    meta["soft_floor"] = floor
    final = clipped
    if floor and final < floor:
        meta["raised_to_floor"] = True
        final = floor
    else:
        meta["raised_to_floor"] = False
    meta["P_promo"] = int(final)
    return int(final), meta


def neighbor_gap_too_wide(
    rt: str,
    ds: str,
    P_new: int,
    live_price: dict[tuple[str, str], float],
) -> tuple[bool, str | None]:
    """邻日同房型：相对差 abs(P_new-P_nb)/P_new >10% → 跳过。"""
    if P_new <= 0:
        return True, "P_new<=0"
    td = datetime.strptime(ds, "%Y-%m-%d").date()
    for delta in (-1, 1):
        nb = (td + timedelta(days=delta)).strftime("%Y-%m-%d")
        p_nb = live_price.get((rt, nb))
        if p_nb is None:
            continue
        gap = abs(float(P_new) - float(p_nb)) / float(P_new)
        if gap > NEIGHBOR_GAP_PCT + 1e-12:
            return True, (
                f"邻日{nb[5:]}={int(p_nb)}，相对差{gap*100:.1f}%>10%"
            )
    return False, None


def evaluate_cell(
    *,
    rt: str,
    ds: str,
    dta: int,
    rho: float,
    P_rule: int | None,
    live: float | None,
    occ: float,
    live_price: dict[tuple[str, str], float],
    state: dict,
    now: datetime,
) -> dict:
    """评估一格促远量。返回 status / reason / P_promo 等。"""
    out: dict[str, Any] = {
        "rt": rt,
        "date": ds,
        "dta": dta,
        "rho": round(float(rho), 3),
        "occ": round(float(occ), 4),
        "P_rule": P_rule,
        "live": live,
        "status": "不触发",
        "reason": "",
        "P_promo": None,
        "trigger": False,
        "write": False,
    }
    if P_rule is None:
        out["reason"] = "无P_rule"
        return out
    if dta < DTA_LO or dta > DTA_HI:
        out["status"] = "禁区"
        out["reason"] = f"dta={dta}不在[{DTA_LO},{DTA_HI}]"
        return out
    if is_cn_legal_holiday(ds):
        out["status"] = "禁区"
        out["reason"] = "法定节假日"
        return out
    if rho <= RHO_BAN_FULL:
        out["status"] = "禁区"
        out["reason"] = f"ρ={rho:.2f}≤0.25将满不促"
        return out
    thr = rho_trigger_threshold(rt)
    if rho < thr:
        out["reason"] = f"ρ={rho:.2f}<门槛{thr}"
        return out
    if occ >= OCC_MAX:
        out["reason"] = f"全店Occ={occ:.3f}≥{OCC_MAX}"
        return out

    # 24h / 连续刀
    st = (state.get("cells") or {}).get(_cell_key(ds, rt)) or {}
    last_ts = _parse_ts(st.get("last_down_ts"))
    consec = int(st.get("consecutive_downs") or 0)
    if last_ts is not None and (now - last_ts) < timedelta(hours=COOLDOWN_HOURS):
        out["status"] = "跳过"
        out["reason"] = f"24h内已下调({st.get('last_down_ts')})"
        return out
    if consec >= MAX_CONSECUTIVE_DOWNS:
        out["status"] = "跳过"
        out["reason"] = f"连续下调已{consec}刀，禁止第3刀"
        return out

    P_promo, pmeta = compute_p_promo(int(P_rule), int(dta), rt)
    out["P_promo"] = P_promo
    out["promo_meta"] = pmeta

    if live is None:
        out["reason"] = "无美团现挂牌，跳过|Δ|门槛"
        # 仍可标记提案，但不进写候选
        out["status"] = "不触发"
        return out

    live_f = float(live)
    if pmeta.get("raised_to_floor") and P_promo >= live_f:
        out["status"] = "因地板跳过"
        out["reason"] = f"促远跌破地板{pmeta.get('soft_floor')}，抬回后无有效下调"
        return out
    if P_promo >= live_f:
        # 无下调（可能地板抬回或现价已更低）
        if pmeta.get("raised_to_floor"):
            out["status"] = "因地板跳过"
            out["reason"] = f"促远跌破地板{pmeta.get('soft_floor')}，抬回后无有效下调"
        else:
            out["reason"] = "促远提案≥现挂牌，无下调"
        return out

    rel = abs(P_promo - live_f) / live_f if live_f else 0.0
    out["delta_vs_live"] = P_promo - live_f
    out["delta_pct_vs_live"] = round(rel if P_promo < live_f else -rel, 4)
    # 统一用带符号降幅
    out["delta_pct_vs_live"] = round((P_promo - live_f) / live_f, 4)

    if rel < LIVE_MIN_PCT - 1e-12:
        out["reason"] = "相对现挂牌|Δ|<3%"
        return out

    bad, why = neighbor_gap_too_wide(rt, ds, P_promo, live_price)
    if bad:
        out["status"] = "因差>10跳过"
        out["reason"] = why or "邻日差>10%"
        return out

    # 触发写候选
    out["trigger"] = True
    out["write"] = True
    out["status"] = "会触发"
    peel_note = "抵消f_lead + " if pmeta.get("peeled_f_lead") else "DTA7无需抵消1.04；"
    if rt in WEAK_RTS:
        kind = "弱房型−8%"
    elif rt in GUARD_RTS:
        kind = "护价型−4%"
    else:
        kind = "默认−6%"
    if pmeta.get("peeled_f_lead"):
        out["reason"] = f"抵消f_lead + {kind}"
    else:
        out["reason"] = f"{peel_note}{kind}"
    out["trigger_source"] = "促远量"
    return out


def apply_far_promo(
    *,
    caps: dict[str, int],
    avail: dict[str, dict[str, int]],
    by_date_meta: dict[str, dict],
    live_price: dict[tuple[str, str], float],
    today: str,
    now: datetime | None = None,
    state: dict | None = None,
    state_path: Path | None = None,
    dry_run: bool = True,
) -> dict:
    """对 by_date_meta 中 dta∈[3,7] 格子评估促远量。

    触发写候选时：
      - 把 meta['P_reason'] / 写入价改为 P_promo
      - meta['trigger_source']='促远量'
      - meta['far_promo']=评估详情

    返回汇总（triggers / skips / scanned），并在非 dry_run 时更新状态。
    不写 Hostex；只改内存 meta + 可选状态文件。
    """
    now = now or datetime.now()
    state = state if state is not None else load_state(state_path)
    today_d = datetime.strptime(today, "%Y-%m-%d").date()
    # 先按现价对齐已被覆盖的格子（不写价），再评估新的促远触发
    align_promo_state_to_live(state, live_price, now)

    scanned: list[dict] = []
    triggers: list[dict] = []
    skips: list[dict] = []

    # 预计算每日 Occ
    all_dates = sorted(by_date_meta.keys())
    occ_by_date = {ds: hotel_occ(avail, caps, ds) for ds in all_dates}

    for ds in all_dates:
        dta = (datetime.strptime(ds, "%Y-%m-%d").date() - today_d).days
        if dta < DTA_LO or dta > DTA_HI:
            continue
        rt_map = by_date_meta.get(ds) or {}
        occ = occ_by_date.get(ds, 0.0)
        for rt, meta in list(rt_map.items()):
            if not meta:
                continue
            P_rule = meta.get("P_rule")
            live = meta.get("live")
            if live is None:
                live = live_price.get((rt, ds))
            rho = float(meta.get("rho") if meta.get("rho") is not None else 1.0)
            ev = evaluate_cell(
                rt=rt, ds=ds, dta=dta, rho=rho, P_rule=P_rule, live=live,
                occ=occ, live_price=live_price, state=state, now=now,
            )
            scanned.append(ev)
            meta["far_promo"] = ev
            if ev.get("write"):
                P_promo = int(ev["P_promo"])
                meta["P_reason"] = P_promo
                meta["P_promo"] = P_promo
                meta["trigger_source"] = "促远量"
                meta["reason_short"] = ev.get("reason")
                meta["far_promo_override"] = True
                # delta vs original rule for audit
                if P_rule:
                    meta["delta_pct"] = round(P_promo / float(P_rule) - 1.0, 4)
                triggers.append(ev)
                # 状态：dry-run 不落盘，但仍可在返回里预演
                key = _cell_key(ds, rt)
                prev = (state.get("cells") or {}).get(key) or {}
                new_cell = {
                    "last_down_ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "consecutive_downs": int(prev.get("consecutive_downs") or 0) + 1,
                    "last_price": P_promo,
                    "last_live": live,
                    "P_rule": P_rule,
                    # 保护键：本轮成功落地时间/价格。不沿用上一轮 landed_*，避免滚动重置。
                    "landed_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "landed_price": P_promo,
                    "superseded": False,
                }
                if not dry_run:
                    state.setdefault("cells", {})[key] = new_cell
                ev["state_preview"] = new_cell
            elif ev.get("status", "").endswith("跳过") or "跳过" in str(ev.get("status")):
                skips.append(ev)

    if not dry_run:
        save_state(state, state_path)

    drop_pcts = [
        float(t["delta_pct_vs_live"])
        for t in triggers
        if t.get("delta_pct_vs_live") is not None
    ]
    summary = {
        "n_scan": len(scanned),
        "n_trigger": len(triggers),
        "n_skip": len(skips),
        "max_drop_pct": min(drop_pcts) if drop_pcts else None,
        "avg_drop_pct": (sum(drop_pcts) / len(drop_pcts)) if drop_pcts else None,
        "occ_by_date": {k: round(v, 4) for k, v in occ_by_date.items()
                        if DTA_LO <= (datetime.strptime(k, "%Y-%m-%d").date() - today_d).days <= DTA_HI},
        "dry_run": dry_run,
        "holiday_note": (
            "法定节假日用 far_lead_promo.CN_LEGAL_HOLIDAYS；"
            "覆盖国庆/中秋等，详见 README"
        ),
    }
    return {
        "summary": summary,
        "triggers": triggers,
        "skips": skips,
        "scanned": scanned,
        "state": state,
    }


def selfcheck_unit() -> dict:
    """无网络单元小测：触发/禁区/剥 lead/邻日/地板。"""
    checks = []

    def ok(name, cond, detail=""):
        checks.append({"name": name, "ok": bool(cond), "detail": detail})

    # peel + weak -8%
    p, m = compute_p_promo(260, 6, "电竞单人")
    ok("11-11电竞单人≈230", p == 230, f"got={p} meta={m}")
    p2, m2 = compute_p_promo(540, 6, "电竞四人")
    ok("11-11电竞四人≈480", p2 == 480, f"got={p2}")
    p3, _ = compute_p_promo(310, 6, "豪华单人")
    ok("11-11豪华单人≈280", p3 == 280, f"got={p3}")
    p4, m4 = compute_p_promo(420, 7, "电竞双人")
    ok("DTA7不剥lead", m4.get("peeled_f_lead") is False and p4 == 400, f"got={p4} {m4}")
    p5, _ = compute_p_promo(300, 7, "商务双床")
    ok("商务双床弱-8%", p5 == 280, f"got={p5}")

    # 禁区
    live_price = {("电竞四人", "2026-11-07"): 550, ("电竞四人", "2026-11-09"): 490}
    st = {"cells": {}}
    now = datetime(2026, 11, 5, 12, 0, 0)
    ev = evaluate_cell(
        rt="电竞四人", ds="2026-11-08", dta=3, rho=1.0, P_rule=540, live=500,
        occ=0.0, live_price=live_price, state=st, now=now,
    )
    ok("邻日差跳过", ev["status"] == "因差>10跳过", ev.get("reason"))

    ev2 = evaluate_cell(
        rt="商务大床", ds="2026-11-09", dta=4, rho=1.0, P_rule=300, live=270,
        occ=0.0, live_price={}, state=st, now=now,
    )
    ok("地板跳过", "地板" in ev2["status"], ev2.get("reason"))

    ev3 = evaluate_cell(
        rt="电竞单人", ds="2026-10-03", dta=5, rho=1.0, P_rule=260, live=250,
        occ=0.0, live_price={}, state=st, now=now,
    )
    ok("国庆禁区", ev3["status"] == "禁区" and "假日" in ev3["reason"], ev3.get("reason"))

    ev4 = evaluate_cell(
        rt="电竞单人", ds="2026-11-11", dta=2, rho=1.0, P_rule=260, live=250,
        occ=0.0, live_price={}, state=st, now=now,
    )
    ok("dta<3禁区", "dta=" in ev4["reason"], ev4.get("reason"))

    ev5 = evaluate_cell(
        rt="豪华单人", ds="2026-11-11", dta=6, rho=0.2, P_rule=310, live=290,
        occ=0.0, live_price={}, state=st, now=now,
    )
    ok("ρ≤0.25禁区", "0.25" in ev5["reason"], ev5.get("reason"))

    # 连续 3 刀
    st2 = {"cells": {
        "2026-11-11|电竞单人": {
            "last_down_ts": "2026-11-01 12:00:00",
            "consecutive_downs": 2,
        }
    }}
    ev6 = evaluate_cell(
        rt="电竞单人", ds="2026-11-11", dta=6, rho=1.0, P_rule=260, live=250,
        occ=0.0, live_price={}, state=st2, now=now,
    )
    ok("禁连续3刀", "3刀" in ev6["reason"], ev6.get("reason"))

    # 保护：11-13 08:08 落地后 09:05 不得抬回
    st_p = {"cells": {
        "2026-11-20|电竞大床": {
            "last_down_ts": "2026-11-13 08:08:10",
            "last_price": 400,
        }
    }}
    now_p = datetime(2026, 11, 13, 9, 5, 0)
    blk = should_block_regular_write(
        rt="电竞大床", ds="2026-11-20", live=400, p_target=420,
        rem=3, cap=3, state=st_p, now=now_p,
    )
    ok("11-13保护拦截抬回", blk["block"] is True, blk.get("reason"))
    blk2 = should_block_regular_write(
        rt="电竞大床", ds="2026-11-21", live=400, p_target=420,
        rem=3, cap=3, state=st_p, now=now_p,
    )
    ok("不同格不拦截", blk2["block"] is False, blk2.get("reason"))

    failed = [c for c in checks if not c["ok"]]
    return {"ok": not failed, "n": len(checks), "fails": failed, "checks": checks}


if __name__ == "__main__":
    print(json.dumps(selfcheck_unit(), ensure_ascii=False, indent=2))
