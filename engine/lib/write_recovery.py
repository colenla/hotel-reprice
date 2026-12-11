"""Formal, auditable recovery helpers for manual_review (and similar) writes.

Successful channel POSTs are bound to frozen plan identity and original API
audit evidence. Hold-cell official-readback drift can be isolated as a durable
anomaly without loosening the Ctrip exact-or-0.88P band, and without applying
unverified prices to the ledger.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from .channel_writer import build_targets, group_ranges, half, listing_result_key, now_sh
from .durable_json import atomic_write_json


class AdoptError(ValueError):
    """Write-audit evidence is missing, malformed, or does not match the frozen plan."""


def cell_key(c: dict) -> str:
    return f"{c['stay_date']}|{c['room_type']}"


def expected_listing_payloads(cells: list[dict]) -> dict[str, list[dict]]:
    """Recompute the exact listing ranges execute_writes would POST for these cells."""
    targets = build_targets()
    per_listing: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for c in cells:
        P = int(c["P_proposed"])
        rt = c["room_type"]
        if rt not in targets:
            raise AdoptError(f"unknown room_type in frozen plan: {rt}")
        for ch, lid, mode in targets[rt]:
            price = P if mode == "full" else half(P)
            per_listing[listing_result_key(ch, lid)].append((c["stay_date"], int(price)))
    out: dict[str, list[dict]] = {}
    for key, pairs in per_listing.items():
        out[key] = [{"start": a, "end": b, "price": int(p)} for a, b, p in group_ranges(pairs)]
    return out


def _normalize_ranges(ranges: Any) -> list[dict]:
    if not isinstance(ranges, list):
        raise AdoptError("result ranges must be a list")
    out = []
    for r in ranges:
        if not isinstance(r, dict):
            raise AdoptError("range must be an object")
        try:
            out.append({"start": str(r["start"]), "end": str(r["end"]), "price": int(r["price"])})
        except (KeyError, TypeError, ValueError) as e:
            raise AdoptError(f"invalid range fields: {e}") from e
    return out


def load_audit_results(obj: Any) -> list[dict]:
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict) and isinstance(obj.get("results"), list):
        return obj["results"]
    raise AdoptError("audit is not a write_result object or results list")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def adopt_write_audit(
    obj: Any,
    *,
    to_write: list[dict],
    required_sha256: str | None = None,
    file_sha256: str | None = None,
    allow_partial: bool = True,
    allow_reused: bool = False,
) -> dict[str, Any]:
    """Validate audit evidence against the frozen to_write plan.

    Returns a record with ok_keys only when ranges, listing identity, and
    error_code==200 agree with the plan. Tamper or schema problems raise
    AdoptError and must not be persisted as success.
    """
    if required_sha256:
        if not file_sha256:
            raise AdoptError("audit sha256 required but file hash missing")
        if file_sha256.lower() != required_sha256.lower():
            raise AdoptError("audit sha256 mismatch")
    results = load_audit_results(obj)
    expected = expected_listing_payloads(to_write)
    problems: list[str] = []
    ok_keys: list[str] = []
    seen: set[str] = set()
    for item in results:
        if not isinstance(item, dict):
            problems.append("non-object result row")
            continue
        key = item.get("listing_key")
        if not key or not isinstance(key, str):
            problems.append("result missing listing_key")
            continue
        if key in seen:
            problems.append(f"{key}: duplicate listing_key")
            continue
        seen.add(key)
        ok_flag = bool(item.get("ok"))
        code = item.get("error_code")
        reused = bool(item.get("reused"))
        if ok_flag and code != 200:
            problems.append(f"{key}: ok flag with error_code={code}")
            continue
        if ok_flag and reused and not allow_reused:
            problems.append(f"{key}: reused row is not original API evidence")
            continue
        if key not in expected:
            problems.append(f"{key}: listing not in frozen to_write plan")
            continue
        try:
            norm = _normalize_ranges(item.get("ranges"))
        except AdoptError as e:
            problems.append(f"{key}: {e}")
            continue
        if norm != expected[key]:
            problems.append(f"{key}: ranges do not match frozen plan")
            continue
        if ok_flag:
            ok_keys.append(key)
    if problems:
        raise AdoptError("write audit rejected: " + "; ".join(problems))
    missing = sorted(set(expected) - set(ok_keys))
    if missing and not allow_partial:
        raise AdoptError("write audit incomplete, missing ok listings: " + ",".join(_tail_key(k) for k in missing))
    return {
        "ok_keys": ok_keys,
        "n_ok": len(ok_keys),
        "n_expected": len(expected),
        "missing_ok_keys": missing,
        "sha256": file_sha256,
        "complete": not missing,
    }


def _tail_key(listing_key: str) -> str:
    if ":" not in listing_key:
        return listing_key[-4:] if listing_key else ""
    ch, lid = listing_key.split(":", 1)
    return f"{ch}:{lid[-4:]}"


def split_written_and_hold(plan: dict) -> tuple[list[dict], list[dict]]:
    written = list(plan.get("to_write") or [])
    written_keys = {cell_key(c) for c in written}
    holds = [c for c in (plan.get("effective") or []) if cell_key(c) not in written_keys]
    return written, holds


def classify_verify(
    written_checks: list[dict],
    hold_checks: list[dict],
) -> dict[str, Any]:
    written_fail = [c for c in written_checks if not c.get("ok")]
    hold_fail = [c for c in hold_checks if not c.get("ok")]
    hold_ok = [c for c in hold_checks if c.get("ok")]
    written_ok = [c for c in written_checks if c.get("ok")]
    grid_all_ok = (not written_fail) and (not hold_fail)
    return {
        "n_written": len(written_checks),
        "n_written_ok": len(written_ok),
        "n_written_fail": len(written_fail),
        "n_hold": len(hold_checks),
        "n_hold_ok": len(hold_ok),
        "n_hold_anomalies": len(hold_fail),
        "written_ok": not written_fail,
        "grid_all_ok": grid_all_ok,
        "written_failures": written_fail,
        "hold_anomalies": hold_fail,
        "verified_cells": written_ok + hold_ok,
    }


def anomaly_records(decision_id: str, checks: list[dict], *, kind: str) -> list[dict]:
    rows = []
    for c in checks:
        bad = [ch for ch in (c.get("channels") or []) if not ch.get("ok")]
        rows.append({
            "decision_id": decision_id,
            "kind": kind,
            "stay_date": c.get("stay_date"),
            "room_type": c.get("room_type"),
            "P_effective": c.get("P_effective"),
            "isolated_at": now_sh(),
            "channels": [
                {
                    "channel_type": ch.get("channel_type"),
                    "listing_tail": ch.get("listing_tail"),
                    "expected_sell_or_half": ch.get("expected_sell_or_half"),
                    "readback": ch.get("readback"),
                    "note": ch.get("note"),
                }
                for ch in bad
            ],
            "note": "official_readback_mismatch_isolated; not treated as confirmed sell price; caliber unchanged",
        })
    return rows


def append_readback_anomalies(path: Path, entries: list[dict], *, decision_id: str) -> dict:
    path = Path(path)
    data: dict[str, Any] = {"version": 1, "entries": []}
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
            raise RuntimeError("invalid readback anomaly store")
        data = raw
    data["entries"].extend(entries)
    data["updated_at"] = now_sh()
    data["last_decision_id"] = decision_id
    atomic_write_json(path, data)
    return data


def cells_for_ledger(plan: dict, classified: dict) -> list[dict]:
    """Only verified written and verified hold cells may enter the ledger."""
    ok_keys = {cell_key(c) for c in classified.get("verified_cells") or []}
    out = []
    for c in plan.get("effective") or []:
        if cell_key(c) in ok_keys:
            out.append(c)
    return out


class MerchantConfirmError(ValueError):
    """Merchant-backend confirmation is missing, unauthorized, or malformed."""


def _listing_tail(rule: dict) -> str:
    if rule.get("listing_tail"):
        return str(rule["listing_tail"])
    if rule.get("listing_id"):
        return str(rule["listing_id"])[-4:]
    return ""


def _listing_matches(channel: dict, rule: dict) -> bool:
    if channel.get("channel_type") != rule.get("channel_type", "meituan_hotel"):
        return False
    tail = _listing_tail(rule)
    return bool(tail) and str(channel.get("listing_tail") or "") == tail


def _in_stay_range(stay_date: str, rule: dict) -> bool:
    start = str(rule.get("stay_start") or rule.get("stay_date") or "")
    end = str(rule.get("stay_end") or rule.get("stay_date") or start)
    if not start:
        return True
    return start <= str(stay_date) <= end


def load_merchant_backend_confirm(obj: Any, *, required_authorization_source: str) -> dict[str, Any]:
    """Validate a user-authorized merchant-backend hangpai confirmation.

    This does not invent Hostex calendar success. It records which Hostex
    listing readbacks may be excluded (超团 misread) or replaced by an
    explicit EBooking hangpai, and only when the CLI authorization source
    is present in the confirmation.
    """
    if not required_authorization_source:
        raise MerchantConfirmError("authorization source required")
    if not isinstance(obj, dict):
        raise MerchantConfirmError("confirmation must be an object")
    sources = obj.get("authorization_sources") or obj.get("authorization_source")
    if isinstance(sources, str):
        sources = [sources]
    if not isinstance(sources, list) or not all(isinstance(s, str) and s for s in sources):
        raise MerchantConfirmError("authorization_sources required")
    if required_authorization_source not in sources:
        raise MerchantConfirmError("authorization source is not in the confirmation")
    excludes = obj.get("exclude_hostex_listings") or []
    hangpai = obj.get("confirmed_hangpai") or []
    if not isinstance(excludes, list) or not isinstance(hangpai, list):
        raise MerchantConfirmError("exclude_hostex_listings and confirmed_hangpai must be lists")
    out_ex: list[dict] = []
    out_hp: list[dict] = []
    for r in excludes:
        if not isinstance(r, dict) or not _listing_tail(r):
            raise MerchantConfirmError("exclude rule missing listing_id or listing_tail")
        if r.get("channel_type") and r["channel_type"] != "meituan_hotel":
            raise MerchantConfirmError("exclude_hostex_listings only supports meituan_hotel")
        out_ex.append(dict(r))
    for r in hangpai:
        if not isinstance(r, dict):
            raise MerchantConfirmError("confirmed_hangpai rule must be an object")
        # Room-level notes without a listing are documentation only.
        if not r.get("listing_id") and not r.get("listing_tail"):
            continue
        try:
            confirmed = int(r["P_confirmed"])
        except (KeyError, TypeError, ValueError) as e:
            raise MerchantConfirmError(f"confirmed_hangpai requires integer P_confirmed: {e}") from e
        if confirmed <= 0:
            raise MerchantConfirmError("P_confirmed must be a positive integer")
        out_hp.append({**r, "P_confirmed": confirmed, "channel_type": r.get("channel_type") or "meituan_hotel"})
    if not out_ex and not out_hp:
        raise MerchantConfirmError("confirmation has no actionable listing rules")
    return {
        "version": int(obj.get("version") or 1),
        "authorization_sources": list(sources),
        "authorization_source": required_authorization_source,
        "close_instruction": obj.get("close_instruction"),
        "exclude_hostex_listings": out_ex,
        "confirmed_hangpai": out_hp,
        "note": obj.get("note"),
    }


def confirm_listing_tails(confirm: dict) -> set[tuple[str, str]]:
    """(channel_type, listing_tail) that must not be re-POSTed under this confirm."""
    tails: set[tuple[str, str]] = set()
    for r in list(confirm.get("exclude_hostex_listings") or []) + list(confirm.get("confirmed_hangpai") or []):
        ch = r.get("channel_type") or "meituan_hotel"
        tail = _listing_tail(r)
        if tail:
            tails.add((ch, tail))
    return tails


def apply_merchant_backend_confirm(
    written_checks: list[dict],
    confirm: dict,
) -> dict[str, Any]:
    """Adjust written-cell checks using a validated merchant-backend confirmation.

    - Excluded 超团 Hostex listings do not block close and are not treated as
      Hostex hangpai success (original readback is preserved).
    - Confirmed EBooking hangpai replaces Hostex readback for that listing.
      If it equals the frozen plan P, the channel may pass and the cell may
      enter the ledger. If it differs, the cell does not block close but is
      not ledgered at the frozen plan P.
    Ctrip / Douyin / other Meituan listing calibers are unchanged.
    """
    adjusted: list[dict] = []
    ledger_cells: list[dict] = []
    hangpai_diffs: list[dict] = []
    excluded_notes: list[dict] = []
    blocking: list[dict] = []
    for cell in written_checks:
        stay = cell.get("stay_date")
        rt = cell.get("room_type")
        new_channels: list[dict] = []
        has_blocking = False
        differs = False
        for ch in cell.get("channels") or []:
            ch2 = dict(ch)
            ex = next(
                (
                    r
                    for r in (confirm.get("exclude_hostex_listings") or [])
                    if _listing_matches(ch, r) and _in_stay_range(stay, r) and r.get("room_type", rt) == rt
                ),
                None,
            )
            hp = next(
                (
                    r
                    for r in (confirm.get("confirmed_hangpai") or [])
                    if _listing_matches(ch, r) and _in_stay_range(stay, r) and r.get("room_type", rt) == rt
                ),
                None,
            )
            if ex:
                ch2["ignored_for_written_ok"] = True
                ch2["merchant_backend_confirm"] = "excluded_chaotuan_hostex_misread"
                ch2["hostex_readback_preserved"] = ch.get("readback")
                excluded_notes.append({
                    "stay_date": stay,
                    "room_type": rt,
                    "listing_tail": ch.get("listing_tail"),
                    "hostex_readback": ch.get("readback"),
                    "reason": ex.get("reason") or "chaotuan_group_buy_misread_as_hangpai",
                })
            elif hp:
                confirmed = int(hp["P_confirmed"])
                expected = ch.get("expected_sell_or_half")
                ch2["merchant_backend_hangpai"] = confirmed
                ch2["hostex_readback_not_used"] = ch.get("readback")
                ch2["readback"] = confirmed
                if expected is not None and abs(float(confirmed) - float(expected)) < 0.01:
                    ch2["ok"] = True
                    ch2["note"] = "merchant_backend_confirmed_hangpai_matches_plan"
                else:
                    ch2["ok"] = False
                    ch2["ignored_for_written_ok"] = True
                    ch2["note"] = "merchant_backend_confirmed_hangpai_differs_from_plan"
                    differs = True
            new_channels.append(ch2)
            if (not ch2.get("ok")) and (not ch2.get("ignored_for_written_ok")):
                has_blocking = True
        cell2 = dict(cell)
        cell2["channels"] = new_channels
        cell2["hangpai_differs_from_plan"] = bool(differs)
        cell2["close_ok"] = not has_blocking
        cell2["ok"] = bool((not has_blocking) and (not differs))
        adjusted.append(cell2)
        if not cell2["close_ok"]:
            blocking.append(cell2)
        elif differs:
            hangpai_diffs.append(cell2)
        else:
            ledger_cells.append(cell2)
    return {
        "adjusted_written_checks": adjusted,
        "close_checks": [{**c, "ok": c["close_ok"]} for c in adjusted],
        "ledger_cells": ledger_cells,
        "hangpai_diffs": hangpai_diffs,
        "excluded_notes": excluded_notes,
        "blocking_failures": blocking,
        "written_ok": not blocking,
    }

