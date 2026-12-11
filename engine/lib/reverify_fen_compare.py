"""Independent integer-fen official compare for the weidian reverify path.

This module is the auditable source of truth for reverify evidence notes and
ok flags. It must not call or copy verify_official_readback. The main
channel writer is unchanged and may still use float-yuan rules for writes.

Rules (all arithmetic in integers after Decimal-exact fen conversion):

- Pfen = P_strategy_yuan * 100. P must be a positive int; bool is not money.
- Ctrip expected_fen is always Pfen.
  exact iff observedFen == Pfen (note "exact").
  else net iff abs(observedFen * 100 - Pfen * 88) <= max(30000, 3 * Pfen)
  (closed interval; note "net_approx_0.88_compatible_not_frontend").
  1 fen outside the band, or 1 fen off exact sell P but outside the net
  band, is reject.
- Meituan: observedFen == Pfen, note "exact".
- TikTok / weidian_priceFen: expected = int(round(P / 2)) * 100 (one half,
  Python round-half-even), observedFen must equal that, note "exact".
- observed yuan is converted with Decimal to exact fen; NaN, Inf, non-exact
  fen, missing, and bool values fail closed. A writer ok bool is never used.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from .channel_writer import build_targets
from .chaotuan import hangpai_targets, is_chaotuan_id
from .weidian_export import ROOM_TYPES

RULE_ID = "keyi.weidian-reverify-fen-compare.v1"
NOTE_EXACT = "exact"
NOTE_NET = "net_approx_0.88_compatible_not_frontend"
NOTE_MISMATCH = "mismatch"
CHANNELS = ("ctrip", "meituan_hotel", "tiktok")


def _reject_bool_as_money(v: Any) -> bool:
    return isinstance(v, bool)


def p_yuan_to_pfen(p: Any) -> tuple[int | None, str]:
    if _reject_bool_as_money(p):
        return None, "bool_not_money"
    if not isinstance(p, int) or isinstance(p, bool) or p <= 0:
        return None, "p_not_positive_int"
    return p * 100, "ok"


def weidian_half_fen(p_yuan: int) -> int:
    """One-fold half in fen: int(round(P / 2)) * 100, banker's rounding."""
    return int(round(p_yuan / 2)) * 100


def yuan_to_fen_exact(v: Any) -> tuple[int | None, str]:
    if v is None:
        return None, "missing"
    if _reject_bool_as_money(v):
        return None, "bool_not_money"
    try:
        if isinstance(v, int) and not isinstance(v, bool):
            d = Decimal(v)
        elif isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")):
                return None, "nan_or_inf"
            d = Decimal(str(v))
        elif isinstance(v, str):
            text = v.strip()
            if not text:
                return None, "unparsable"
            d = Decimal(text)
        elif isinstance(v, Decimal):
            d = v
        else:
            return None, f"unsupported_type_{type(v).__name__}"
    except (InvalidOperation, ValueError):
        return None, "unparsable"
    if d.is_nan() or d.is_infinite():
        return None, "nan_or_inf"
    fen = d * Decimal(100)
    if fen != fen.to_integral_value():
        return None, "not_exact_fen"
    return int(fen), "ok"


def observation_to_fen(quote: dict[str, Any] | None) -> tuple[int | None, str, Any]:
    """Convert a quote to exact fen. Keep the raw yuan observation."""
    if not quote:
        return None, "missing", None
    raw = quote["observed_yuan_raw"] if "observed_yuan_raw" in quote else quote.get("price")
    declared = quote.get("observed_fen")
    if declared is not None:
        if _reject_bool_as_money(declared):
            return None, "bool_not_money", raw
        if not isinstance(declared, int) or isinstance(declared, bool):
            return None, "observed_fen_not_int", raw
    fen, parse = yuan_to_fen_exact(raw) if raw is not None else (
        (declared, "ok") if declared is not None else (None, "missing")
    )
    if raw is None and declared is None:
        return None, "missing", None
    if raw is not None and parse != "ok":
        return None, parse, raw
    if declared is not None and fen is not None and declared != fen:
        return None, "yuan_fen_inconsistent", raw
    if fen is None:
        return None, parse, raw
    return fen, "ok", raw


def classify_ctrip(pfen: int, observed_fen: int) -> tuple[bool, str]:
    if observed_fen == pfen:
        return True, NOTE_EXACT
    left = observed_fen * 100
    right = pfen * 88
    band = max(30000, 3 * pfen)
    if abs(left - right) <= band:
        return True, NOTE_NET
    return False, NOTE_MISMATCH


def classify_meituan(pfen: int, observed_fen: int) -> tuple[bool, str]:
    if observed_fen == pfen:
        return True, NOTE_EXACT
    return False, NOTE_MISMATCH


def classify_tiktok(half_fen: int, observed_fen: int) -> tuple[bool, str]:
    if observed_fen == half_fen:
        return True, NOTE_EXACT
    return False, NOTE_MISMATCH


def classify_channel(
    channel_type: str,
    p_yuan: Any,
    *,
    observed_fen: int | None = None,
    observed_yuan_raw: Any = None,
    quote: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Independent classification. Does not read any writer ok bool."""
    pfen, p_parse = p_yuan_to_pfen(p_yuan)
    raw = observed_yuan_raw
    fen = observed_fen
    fen_parse = "ok" if fen is not None and not _reject_bool_as_money(fen) and isinstance(fen, int) else None
    if quote is not None:
        fen, fen_parse, raw = observation_to_fen(quote)
    elif fen is None:
        fen, fen_parse = yuan_to_fen_exact(raw)
        if fen_parse != "ok":
            fen = None
    elif _reject_bool_as_money(fen) or not isinstance(fen, int):
        fen, fen_parse = None, "observed_fen_not_int"
    else:
        if raw is not None:
            from_raw, raw_parse = yuan_to_fen_exact(raw)
            if raw_parse != "ok":
                fen, fen_parse = None, raw_parse
            elif from_raw != fen:
                fen, fen_parse = None, "yuan_fen_inconsistent"
            else:
                fen_parse = "ok"
        else:
            fen_parse = "ok"

    if pfen is None:
        return _result(channel_type, None, None, raw, p_parse, False, NOTE_MISMATCH, None)
    expected = weidian_half_fen(p_yuan) if channel_type == "tiktok" else pfen
    if fen is None or fen_parse != "ok":
        return _result(channel_type, expected, fen, raw, fen_parse or "missing", False, NOTE_MISMATCH, pfen)
    if channel_type == "ctrip":
        ok, note = classify_ctrip(pfen, fen)
    elif channel_type == "meituan_hotel":
        ok, note = classify_meituan(pfen, fen)
    elif channel_type == "tiktok":
        ok, note = classify_tiktok(expected, fen)
    else:
        return _result(channel_type, expected, fen, raw, "ok", False, "unsupported_channel", pfen)
    return _result(channel_type, expected, fen, raw, "ok", ok, note, pfen)


def _result(
    channel_type: str,
    expected_fen: int | None,
    observed_fen: int | None,
    observed_yuan_raw: Any,
    fen_parse: str,
    ok: bool,
    note: str,
    pfen: int | None,
) -> dict[str, Any]:
    if ok is not True and ok is not False:
        raise TypeError("ok must be a real bool")
    return {
        "ruleId": RULE_ID,
        "channel_type": channel_type,
        "Pfen": pfen,
        "expected_fen": expected_fen,
        "observed_fen": observed_fen,
        "observed_yuan_raw": observed_yuan_raw,
        "fen_parse": fen_parse,
        "ok": ok,
        "note": note,
        "writerOkUnused": True,
    }


def compare_official_fen(
    cells: list[dict],
    quotes: list[dict],
) -> tuple[list[dict], list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Build per-cell reverify results from official quotes using integer fen only."""
    name_to_id = {n: i for i, n in ROOM_TYPES}
    targets = build_targets()
    qm: dict[tuple[str, str, str], dict] = {}
    for q in quotes:
        qm[(q["channel_type"], str(q["listing_id"]), q["stay_date"])] = q
    results: list[dict] = []
    for c in cells:
        p = c["P_proposed"]
        pfen, p_parse = p_yuan_to_pfen(p)
        half_fen = weidian_half_fen(int(p)) if p_parse == "ok" else None
        cell_ok = True if p_parse == "ok" else False
        channels: list[dict] = []
        for ch, lid, _mode in hangpai_targets(targets[c["room_type"]]):
            quote = qm.get((ch, str(lid), c["stay_date"]))
            classified = classify_channel(ch, p, quote=quote)
            row = {
                "channel_type": ch,
                "listing_id": str(lid),
                "listing_tail": str(lid)[-4:],
                "expected_fen": classified["expected_fen"],
                "observed_yuan_raw": classified["observed_yuan_raw"],
                "observed_fen": classified["observed_fen"],
                "fen_parse": classified["fen_parse"],
                "ok": classified["ok"] is True,
                "note": classified["note"],
                "ruleId": RULE_ID,
            }
            if row["ok"] is not True:
                cell_ok = False
            channels.append(row)
        if not channels:
            cell_ok = False
        results.append({
            "stay_date": c["stay_date"],
            "roomTypeId": name_to_id[c["room_type"]],
            "room_type": c["room_type"],
            "P_strategy_yuan": int(p) if p_parse == "ok" else p,
            "Pfen": pfen,
            "weidian_priceFen": half_fen,
            "ok": cell_ok is True,
            "channels": channels,
        })
    expected_keys = set()
    for c in cells:
        for ch, lid, _mode in hangpai_targets(targets[c["room_type"]]):
            expected_keys.add((ch, str(lid), c["stay_date"]))
    got = {
        (q["channel_type"], str(q["listing_id"]), q["stay_date"])
        for q in quotes
        if not is_chaotuan_id(q.get("listing_id"))
    }
    missing = sorted(expected_keys - got)
    extra = sorted(got - expected_keys)
    return results, missing, extra
