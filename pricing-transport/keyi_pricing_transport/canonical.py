from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> str:
    """Recursive key sort, UTF-8, no spaces. Rejects floats. Same bytes as the TypeScript canonicalJson."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(key, ensure_ascii=False, separators=(",", ":")) + ":" + canonical_json(value[key])
            for key in sorted(value)
        ) + "}"
    raise TypeError("canonical json rejects non-integers, NaN and Infinity")


def compare_reverify_fen(item: dict) -> dict:
    """keyi.weidian-reverify-fen-compare.v1. Not the main price writer's float rule."""
    from decimal import Decimal, InvalidOperation
    channel = item.get("channel_type")
    p = item.get("P_strategy_yuan")
    if isinstance(p, bool) or not isinstance(p, int) or p <= 0 or channel not in ("ctrip", "meituan_hotel", "tiktok"):
        return {"fen_parse": "missing", "note": "mismatch", "ok": False, "expected_fen": None}
    expected = int(round(p / 2)) * 100 if channel == "tiktok" else p * 100
    fen, parse = _parse_fen(item)
    if parse != "ok" or fen is None:
        return {"fen_parse": parse, "note": "mismatch", "ok": False, "expected_fen": expected}
    if channel == "ctrip" and fen != expected:
        delta = abs(fen * 100 - (p * 100) * 88)
        if delta <= max(30000, 3 * (p * 100)):
            return {"fen_parse": "ok", "note": "net_approx_0.88_compatible_not_frontend", "ok": True, "expected_fen": expected}
        return {"fen_parse": "ok", "note": "mismatch", "ok": False, "expected_fen": expected}
    if fen == expected:
        return {"fen_parse": "ok", "note": "exact", "ok": True, "expected_fen": expected}
    return {"fen_parse": "ok", "note": "mismatch", "ok": False, "expected_fen": expected}


def _parse_fen(item: dict) -> tuple[int | None, str]:
    from decimal import Decimal, InvalidOperation
    special = item.get("observed_special")
    if special in ("NaN", "Infinity", "Inf", "-Infinity"):
        return None, "nan_or_inf"
    raw = item.get("observed_yuan_raw")
    fen_input = item.get("observed_fen_input")
    if raw is None and fen_input is None:
        return None, "missing"
    source = fen_input if raw is None else raw
    if isinstance(source, bool):
        return None, "bool_not_money"
    if isinstance(source, float) and (source != source or source in (float("inf"), float("-inf"))):
        return None, "nan_or_inf"
    try:
        fen = Decimal(str(source)) * 100
    except (InvalidOperation, ValueError):
        return None, "not_exact_fen"
    if fen != fen.to_integral_value():
        return None, "not_exact_fen"
    return int(fen), "ok"


def ctrip_class(p_yuan: int, observed_fen: int) -> str:
    """Integer equivalent of verify_official_readback. Exact is the same fen, not a 1-fen slack."""
    if not isinstance(p_yuan, int) or isinstance(p_yuan, bool) or p_yuan <= 0:
        return "reject"
    if not isinstance(observed_fen, int) or isinstance(observed_fen, bool):
        return "reject"
    p_fen = p_yuan * 100
    if observed_fen == p_fen:
        return "exact"
    delta = abs(observed_fen * 100 - p_fen * 88)
    limit = max(30000, 3 * p_fen)
    if delta <= limit:
        return "net_approx_0.88_compatible_not_frontend"
    return "reject"


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def final_price_payload_hash(payload: dict) -> str:
    """Same digest as src/server/final-price.ts finalPricePayloadHash. Not the file sha."""
    rooms = []
    for room in sorted(payload["roomTypes"], key=lambda item: item["roomTypeId"]):
        nights = sorted(room["nights"], key=lambda item: item["date"])
        rooms.append({
            "roomTypeId": room["roomTypeId"],
            "nights": [{"date": night["date"], "priceFen": night["priceFen"]} for night in nights],
        })
    body = {
        "contract": payload["contract"],
        "generatedAt": payload["generatedAt"],
        "staleAfter": payload["staleAfter"],
        "currency": payload["currency"],
        "roomTypes": rooms,
    }
    return sha256_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")))
