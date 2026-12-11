"""Apply confirmed morning / inventory rules — never invent P_proposed.

Historical weekday inputs used for LLM / rule comparison must be listing-
comparable P (lib.listing_comparable_adr). Never compare Hostex 合同应得
(ACCOMMODATION) to listing P, and never use 合同应得×2 as listing.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable

from .channels import plan_for_P
from .constants import MIN_STEP, MORNING_FUTURE_DAYS, MORNING_FUTURE_DAYS_ALLOWED
from .date_scope import valid_stay_date
from .listing_comparable_adr import (
    CALIBER as LISTING_ADR_CALIBER,
    assert_ref_is_listing_comparable,
    refs_for_date,
    refs_for_stay,
)


def in_write_window(stay_date: str) -> bool:
    """Compatibility name: all valid ISO dates are authorized; no date window."""
    return valid_stay_date(stay_date)


def inventory_decreased(available_before: int | None, available_now: int | None) -> bool:
    if available_before is None or available_now is None:
        return False
    return int(available_now) < int(available_before)


def morning_final_P(
    *,
    P_llm: int | None,
    P_current: int | None,
    available_before: int | None,
    available_now: int | None,
) -> dict[str, Any]:
    """At 08:00 after protection expiry: use LLM recompute; take-higher only if inv decreased."""
    if P_llm is None:
        return {
            "ok": False,
            "P_final": None,
            "reason": "missing_llm_P",
            "would_write": False,
            "take_higher_applied": False,
        }
    dec = inventory_decreased(available_before, available_now)
    if dec and P_current is not None and int(P_llm) < int(P_current):
        return {
            "ok": True,
            "P_final": int(P_current),
            "reason": "inventory_decreased_take_higher",
            "would_write": True,
            "take_higher_applied": True,
            "P_llm": int(P_llm),
            "P_current": int(P_current),
        }
    return {
        "ok": True,
        "P_final": int(P_llm),
        "reason": "history_llm_recompute" if not dec else "history_llm_recompute_already_ge_current",
        "would_write": True,
        "take_higher_applied": False,
        "inventory_decreased": dec,
        "P_llm": int(P_llm),
        "P_current": P_current,
    }



def morning_window_dates(as_of: str, future_days: int | None = None) -> list[str]:
    """Today + the next 2 or 3 stay dates (default 3). Inclusive of today."""
    days = MORNING_FUTURE_DAYS if future_days is None else int(future_days)
    if days not in MORNING_FUTURE_DAYS_ALLOWED:
        raise ValueError(f"morning_future_days_must_be_2_or_3:{days}")
    d0 = date.fromisoformat(as_of)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(0, days + 1)]


def monthly_base_of(cell: dict | None) -> int | None:
    """Ledger monthly / month-start base: P_monthly_or_temp_base."""
    if not cell:
        return None
    v = cell.get("P_monthly_or_temp_base")
    if v is None:
        return None
    return int(v)


def listing_ref_primary_P(ref: dict[str, Any] | None) -> int | None:
    """Listing-comparable historical primary ref as int, or None if unusable."""
    if not ref:
        return None
    if refuse_if_history_ref_is_contract_listing(ref):
        return None
    v = ref.get("P_ref_primary")
    if v is None:
        return None
    return int(round(float(v)))


def volume_floor_P(P_base: int, k: int, P_hist: int | None = None) -> int:
    """Floor for future day k: that date's monthly base minus k*MIN_STEP.

    P_hist is accepted for diagnostics but does not raise or lower this floor.
    """
    return int(P_base) - int(k) * MIN_STEP


def morning_today_decision(
    *,
    P_current: int | None,
    P_base: int | None,
    P_llm: int | None = None,
    available_before: int | None = None,
    available_now: int | None = None,
) -> dict[str, Any]:
    """Restore today to monthly base if below; never markdown today if already above.

    Inventory-decrease may allow an LLM uplift above the restore/hold price.
    A 70k monthly target is not a raise reason and is not used here.
    """
    if P_base is None:
        return {
            "ok": False,
            "role": "today",
            "P_final": None,
            "P_base": None,
            "P_current": P_current,
            "reason": "missing_monthly_or_temp_base",
            "would_write": False,
            "take_higher_applied": False,
        }
    if P_current is None:
        return {
            "ok": False,
            "role": "today",
            "P_final": None,
            "P_base": int(P_base),
            "P_current": None,
            "reason": "missing_current_P",
            "would_write": False,
            "take_higher_applied": False,
        }
    cur, base = int(P_current), int(P_base)
    # Never pull today down. Restore if below base; hold if already at/above.
    P_hold = max(cur, base)
    if cur < base:
        reason = "today_restore_to_monthly_base"
    elif cur > base:
        reason = "today_hold_already_above_base"
    else:
        reason = "today_hold_already_at_base"
    take_higher = False
    P_final = P_hold
    dec = inventory_decreased(available_before, available_now)
    if dec and P_llm is not None and int(P_llm) > P_final:
        P_final = int(P_llm)
        take_higher = True
        reason = "inventory_decreased_llm_uplift"
    elif dec and P_llm is not None and int(P_llm) < P_hold:
        # Same effect as the old take-higher: leftover down, LLM lower, keep the higher hold.
        take_higher = True
        reason = "inventory_decreased_take_higher_do_not_markdown_today"
    would_write = abs(P_final - cur) >= MIN_STEP
    if not would_write:
        if P_final != cur and reason == "today_restore_to_monthly_base":
            reason = "today_restore_below_min_step"
        P_final = cur
        would_write = False
    return {
        "ok": True,
        "role": "today",
        "P_final": P_final,
        "P_base": base,
        "P_current": cur,
        "P_llm": None if P_llm is None else int(P_llm),
        "reason": reason,
        "would_write": would_write,
        "take_higher_applied": take_higher,
        "inventory_decreased": dec,
        "T_today": P_hold if not (dec and P_llm is not None and int(P_llm) > P_hold) else int(P_llm),
    }


def morning_future_decision(
    *,
    k: int,
    T_today: int,
    P_current: int | None,
    P_base: int | None,
    P_hist: int | None = None,
    P_llm: int | None = None,
) -> dict[str, Any]:
    """Volume-markdown a future day in the 2–3 day window, farther days cheaper.

    Target is max(T_today - k*MIN_STEP, P_base - k*MIN_STEP). Never raise a
    future cell. If the cell is already at least MIN_STEP cheaper than today,
    do not cut it further (keeps an already-discounted price such as 电竞单人
    240). Out-of-window dates are not evaluated by the caller.
    """
    if P_base is None:
        return {
            "ok": False,
            "role": "future",
            "k": k,
            "P_final": None,
            "P_base": None,
            "P_current": P_current,
            "reason": "missing_monthly_or_temp_base",
            "would_write": False,
            "take_higher_applied": False,
        }
    if P_current is None:
        return {
            "ok": False,
            "role": "future",
            "k": k,
            "P_final": None,
            "P_base": int(P_base),
            "P_current": None,
            "reason": "missing_current_P",
            "would_write": False,
            "take_higher_applied": False,
        }
    if T_today is None:
        return {
            "ok": False,
            "role": "future",
            "k": k,
            "P_final": None,
            "P_base": int(P_base),
            "P_current": int(P_current),
            "reason": "missing_T_today",
            "would_write": False,
            "take_higher_applied": False,
        }
    cur, base = int(P_current), int(P_base)
    P_floor = volume_floor_P(base, k, P_hist)
    P_funnel = int(T_today) - int(k) * MIN_STEP
    P_sugg = max(P_funnel, P_floor)
    used_llm = False
    if P_llm is not None:
        # Clamp: no raise, no breach of floor, at least one step below today when possible.
        clamped = min(int(P_llm), cur)
        clamped = max(clamped, P_floor)
        if clamped >= int(T_today):
            clamped = max(int(T_today) - MIN_STEP, P_floor)
        P_sugg = clamped
        used_llm = True
    # Volume pass never raises a future cell.
    if cur <= P_sugg:
        return {
            "ok": True,
            "role": "future",
            "k": k,
            "P_final": cur,
            "P_base": base,
            "P_current": cur,
            "P_hist": P_hist,
            "P_floor": P_floor,
            "P_funnel": P_funnel,
            "P_target": P_sugg,
            "P_llm": None if P_llm is None else int(P_llm),
            "reason": "future_hold_already_le_volume_target",
            "would_write": False,
            "take_higher_applied": False,
        }
    # Already visibly cheaper than today: do not cut further (e.g. 电竞单人 240).
    if cur <= int(T_today) - MIN_STEP:
        return {
            "ok": True,
            "role": "future",
            "k": k,
            "P_final": cur,
            "P_base": base,
            "P_current": cur,
            "P_hist": P_hist,
            "P_floor": P_floor,
            "P_funnel": P_funnel,
            "P_target": P_sugg,
            "P_llm": None if P_llm is None else int(P_llm),
            "reason": "future_hold_already_cheaper_than_today",
            "would_write": False,
            "take_higher_applied": False,
        }
    reason = "future_volume_markdown_llm_clamped" if used_llm else "future_volume_markdown_window"
    if abs(P_sugg - cur) < MIN_STEP:
        return {
            "ok": True,
            "role": "future",
            "k": k,
            "P_final": cur,
            "P_base": base,
            "P_current": cur,
            "P_hist": P_hist,
            "P_floor": P_floor,
            "P_funnel": P_funnel,
            "P_target": P_sugg,
            "P_llm": None if P_llm is None else int(P_llm),
            "reason": "future_markdown_below_min_step",
            "would_write": False,
            "take_higher_applied": False,
        }
    return {
        "ok": True,
        "role": "future",
        "k": k,
        "P_final": P_sugg,
        "P_base": base,
        "P_current": cur,
        "P_hist": P_hist,
        "P_floor": P_floor,
        "P_funnel": P_funnel,
        "P_target": P_sugg,
        "P_llm": None if P_llm is None else int(P_llm),
        "reason": reason,
        "would_write": True,
        "take_higher_applied": False,
    }


def plan_morning_window(
    *,
    as_of: str,
    get_cell: Callable[[str, str], dict | None],
    room_types: list[str],
    future_days: int | None = None,
    protection_active: Callable[[str, str], dict | None] | None = None,
    inv_before: dict | None = None,
    inv_now: dict | None = None,
    history_bundle: dict | None = None,
    llm_by_cell: dict | None = None,
) -> dict[str, Any]:
    """Build morning decisions for today + the next 2–3 days only."""
    days = MORNING_FUTURE_DAYS if future_days is None else int(future_days)
    dates = morning_window_dates(as_of, days)
    inv_before = inv_before or {}
    inv_now = inv_now or {}
    llm_by_cell = llm_by_cell or {}
    results: list[dict[str, Any]] = []
    t_today: dict[str, int] = {}

    for rt in room_types:
        today_cell = get_cell(as_of, rt) or {}
        P_cur = today_cell.get("P_strategy")
        P_base = monthly_base_of(today_cell)
        hist = history_ref_for_cell(history_bundle or {}, rt, as_of)
        P_hist = listing_ref_primary_P(hist)
        llm = llm_by_cell.get((as_of, rt))
        dec = morning_today_decision(
            P_current=P_cur,
            P_base=P_base,
            P_llm=llm,
            available_before=inv_before.get(rt),
            available_now=inv_now.get(rt),
        )
        prot = protection_active(as_of, rt) if protection_active else None
        row = {
            "stay_date": as_of,
            "room_type": rt,
            "role": "today",
            "k": 0,
            "P_current_strategy": P_cur,
            "P_monthly_or_temp_base": P_base,
            "P_hist_listing": P_hist,
            "P_suggested": dec.get("P_final"),
            "reason": dec.get("reason"),
            "would_write": bool(dec.get("ok") and dec.get("would_write")),
            "take_higher_applied": dec.get("take_higher_applied"),
            "ok": dec.get("ok"),
        }
        if prot:
            row["would_write"] = False
            row["reason"] = "still_under_on_order_protection"
            row["protection_until"] = prot.get("until")
            row["P_suggested"] = P_cur
            if P_cur is not None:
                t_today[rt] = max(int(P_cur), int(P_base) if P_base is not None else int(P_cur))
        else:
            if dec.get("ok") and dec.get("T_today") is not None:
                t_today[rt] = int(dec["T_today"])
            elif P_cur is not None:
                t_today[rt] = int(P_cur)
        results.append(row)

        for stay in dates[1:]:
            k = dates.index(stay)  # 1..N
            cell = get_cell(stay, rt) or {}
            P_cur_f = cell.get("P_strategy")
            P_base_f = monthly_base_of(cell)
            hist_f = history_ref_for_cell(history_bundle or {}, rt, stay)
            P_hist_f = listing_ref_primary_P(hist_f)
            llm_f = llm_by_cell.get((stay, rt))
            T = t_today.get(rt)
            fdec = morning_future_decision(
                k=k,
                T_today=T if T is not None else 0,
                P_current=P_cur_f,
                P_base=P_base_f,
                P_hist=P_hist_f,
                P_llm=llm_f,
            )
            if T is None:
                fdec = {
                    "ok": False,
                    "P_final": None,
                    "reason": "missing_T_today",
                    "would_write": False,
                    "take_higher_applied": False,
                }
            frow = {
                "stay_date": stay,
                "room_type": rt,
                "role": "future",
                "k": k,
                "P_current_strategy": P_cur_f,
                "P_monthly_or_temp_base": P_base_f,
                "P_hist_listing": P_hist_f,
                "P_suggested": fdec.get("P_final"),
                "P_floor": fdec.get("P_floor"),
                "P_funnel": fdec.get("P_funnel"),
                "reason": fdec.get("reason"),
                "would_write": bool(fdec.get("ok") and fdec.get("would_write")),
                "take_higher_applied": False,
                "ok": fdec.get("ok"),
            }
            prot_f = protection_active(stay, rt) if protection_active else None
            if prot_f:
                frow["would_write"] = False
                frow["reason"] = "still_under_on_order_protection"
                frow["protection_until"] = prot_f.get("until")
                frow["P_suggested"] = P_cur_f
            results.append(frow)

    return {
        "as_of": as_of,
        "future_days": days,
        "window_dates": dates,
        "base_field": "P_monthly_or_temp_base",
        "min_step": MIN_STEP,
        "volume_floor": "P_monthly_or_temp_base - k*MIN_STEP",
        "results": results,
    }


def refuse_if_incomplete(
    *,
    has_history: bool,
    artifact_ok: bool,
    write_allowed_flag: bool,
    stay_date: str,
) -> list[str]:
    errs = []
    if not in_write_window(stay_date):
        errs.append("invalid_stay_date")
    if not has_history:
        errs.append("missing_history_inputs")
    if not artifact_ok:
        errs.append("llm_artifact_incomplete")
    if not write_allowed_flag:
        errs.append("write_allowed_false")
    return errs


def cancel_auto_discount_forbidden() -> str:
    return "cancel_does_not_auto_discount"


def formula_fill_forbidden() -> str:
    return "FORBIDDEN: fixed-formula price fill; require LLM P_proposed"




def history_refs_for_date(history_bundle: dict[str, Any], stay_date: str, room_types=None) -> dict[str, Any]:
    """Slice listing-comparable weekday refs for a stay date. Safe for LLM input."""
    bundle = (history_bundle or {}).get("weekday_listing_refs") or history_bundle or {}
    return refs_for_date(bundle, stay_date, room_types)


def history_ref_for_cell(history_bundle: dict[str, Any], room_type: str, stay_date: str) -> dict[str, Any] | None:
    bundle = (history_bundle or {}).get("weekday_listing_refs") or history_bundle or {}
    return refs_for_stay(bundle, room_type, stay_date)


def refuse_if_history_ref_is_contract_listing(ref: dict[str, Any] | None) -> list[str]:
    """Block using 合同应得 as if it were listing P."""
    return assert_ref_is_listing_comparable(ref)


def listing_history_caliber() -> str:
    return LISTING_ADR_CALIBER


def build_cell_out(stay_date: str, room_type: str, P: int, reason: str) -> dict:
    return {
        "stay_date": stay_date,
        "room_type": room_type,
        "P_proposed": P,
        "channel_plan": plan_for_P(P),
        "reason": reason,
    }
