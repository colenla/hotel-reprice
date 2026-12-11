"""Read-only weidian handoff status for the parent/例行.

Never POSTs, never clears PENDING_DELIVERY, never rewrites packs or TTL.
Never prints secrets.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
from typing import Any

from .runtime_paths import reprice_state
from .weidian_ack import discover_ack_paths, read_pending_batch_id
from .weidian_export import (
    PRODUCTION_DATE_HI,
    PRODUCTION_DATE_LO,
    PRODUCTION_NCELLS,
    VERIFIED_V41_BATCH_ID,
    VERIFIED_V41_CONTENT_SHA256,
    fen_rule_holds,
    inbox_root,
    pack_has_january,
)


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return raw if isinstance(raw, dict) else None


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_verified_v41(batch_id: str | None, content_sha: str | None) -> bool:
    if content_sha == VERIFIED_V41_CONTENT_SHA256:
        return True
    if batch_id == VERIFIED_V41_BATCH_ID:
        return True
    if isinstance(batch_id, str) and batch_id.startswith("strategy-EXAMPLE-BATCH"):
        return True
    return False


def _ack_is_delivered_verified(ack: dict[str, Any], *, batch_id: str | None, content_sha: str | None) -> bool:
    ack_batch = ack.get("sourceBatchId") or ack.get("batchId")
    ack_sha = ack.get("contentSha256")
    if batch_id and ack_batch != batch_id:
        return False
    if content_sha and ack_sha != content_sha:
        return False
    if ack.get("status") != "delivered_verified":
        return False
    return ack.get("readbackMatched") is True


def _rows_from_csv(csv_path: Path) -> list[dict]:
    if not csv_path.is_file():
        return []
    text = csv_path.read_text(encoding="utf-8")
    reader = csv.DictReader(io.StringIO(text))
    rows = []
    for rec in reader:
        try:
            p = int(rec["P_strategy_yuan"])
            fen = int(rec["priceFen"])
        except (KeyError, TypeError, ValueError):
            return []
        rows.append({
            "stay_date": rec.get("stay_date") or "",
            "room_type": rec.get("room_type") or "",
            "roomTypeId": rec.get("roomTypeId"),
            "P_strategy_yuan": p,
            "priceFen": fen,
        })
    return rows


def _rows_from_payload_and_ledger(wire: dict[str, Any], ledger: dict[str, Any] | None) -> list[dict]:
    cells = (ledger or {}).get("cells") or {}
    id_to_name = {}
    # Import locally to avoid a hard cycle if ROOM_TYPES moves.
    from .weidian_export import ROOM_TYPES
    for rid, name in ROOM_TYPES:
        id_to_name[rid] = name
    rows = []
    for rt in wire.get("roomTypes") or []:
        rid = rt.get("roomTypeId")
        rname = id_to_name.get(rid)
        for night in rt.get("nights") or []:
            ds = night.get("date") or ""
            fen = night.get("priceFen")
            p = None
            if rname and ds:
                c = cells.get(f"{ds}|{rname}")
                if c and c.get("P_strategy") is not None:
                    p = int(c["P_strategy"])
            rows.append({
                "stay_date": ds,
                "room_type": rname or "",
                "roomTypeId": rid,
                "P_strategy_yuan": p,
                "priceFen": fen,
            })
    return rows


def _dates_from_pack(manifest: dict[str, Any], rows: list[dict], wire: dict[str, Any] | None) -> list[str]:
    dates = [str(r.get("stay_date") or "") for r in rows if r.get("stay_date")]
    if not dates and wire:
        for rt in wire.get("roomTypes") or []:
            for night in rt.get("nights") or []:
                if night.get("date"):
                    dates.append(str(night["date"]))
    rng = manifest.get("dateRange") or []
    dates.extend(str(x) for x in rng if x)
    return dates


def evaluate_handoff_status(
    root: Path | None = None,
    *,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Describe whether the current inbox pack is handable to 酒店微店."""
    root = root or inbox_root()
    current = root / "current"
    manifest = _load_json(current / "MANIFEST.json") or {}
    payload_path = current / "weidian_final_price_batch.json"
    wire = _load_json(payload_path) or {}
    pending = read_pending_batch_id(root)
    batch_id = manifest.get("batchId")
    content_sha = manifest.get("contentSha256")
    date_range = manifest.get("dateRange")
    n_cells = manifest.get("nCells")

    ledger = None
    lp = ledger_path or (reprice_state() / "strategy_ledger_v1.json")
    if lp.is_file():
        try:
            ledger = json.loads(lp.read_text(encoding="utf-8"))
            if not isinstance(ledger, dict):
                ledger = None
        except Exception:
            ledger = None

    rows = _rows_from_csv(current / "P_strategy_vs_priceFen.csv")
    if not rows and wire:
        rows = _rows_from_payload_and_ledger(wire, ledger)
    elif rows and ledger:
        # Prefer live ledger P when present, so fen is checked against current strategy.
        from .weidian_export import ROOM_TYPES
        id_to_name = {rid: name for rid, name in ROOM_TYPES}
        for r in rows:
            rname = r.get("room_type") or id_to_name.get(r.get("roomTypeId"))
            ds = r.get("stay_date")
            if rname and ds:
                c = (ledger.get("cells") or {}).get(f"{ds}|{rname}")
                if c and c.get("P_strategy") is not None:
                    r["P_strategy_yuan"] = int(c["P_strategy"])

    dates = _dates_from_pack(manifest, rows, wire)
    has_january = any(d >= "2027-01-01" for d in dates) or pack_has_january(rows)
    fen_ok = bool(rows) and fen_rule_holds(rows)

    lo = date_range[0] if isinstance(date_range, list) and len(date_range) >= 1 else None
    hi = date_range[1] if isinstance(date_range, list) and len(date_range) >= 2 else None
    complete = (
        lo == PRODUCTION_DATE_LO
        and hi == PRODUCTION_DATE_HI
        and n_cells == PRODUCTION_NCELLS
        and len(rows) in (0, PRODUCTION_NCELLS)  # 0 means we couldn't load rows; don't use len to pass
        and (not rows or len(rows) == PRODUCTION_NCELLS)
        and not has_january
        and fen_ok
    )
    # If rows couldn't be loaded, completeness cannot claim fen_ok; already false.

    ack_delivered = False
    ack_path = None
    if batch_id:
        for p in discover_ack_paths(root, batch_id=batch_id):
            ack = _load_json(p)
            if ack and _ack_is_delivered_verified(ack, batch_id=batch_id, content_sha=content_sha):
                ack_delivered = True
                ack_path = str(p)
                break

    is_v41 = _is_verified_v41(batch_id, content_sha)

    reasons: list[str] = []
    if not pending:
        reasons.append("no_pending")
    if lo != PRODUCTION_DATE_LO or hi != PRODUCTION_DATE_HI:
        reasons.append("date_range_not_complete")
    if n_cells != PRODUCTION_NCELLS:
        reasons.append("nCells_not_336")
    if has_january:
        reasons.append("has_january")
    if not fen_ok:
        reasons.append("fen_rule_not_held")
    if is_v41:
        reasons.append("already_verified_v41_e7366f229085")
    if ack_delivered:
        reasons.append("already_acked_delivered_verified")

    handable = bool(
        pending
        and complete
        and fen_ok
        and not is_v41
        and not ack_delivered
        and not has_january
    )

    return {
        "pendingBatchId": pending,
        "currentBatchId": batch_id,
        "dateRange": date_range,
        "nCells": n_cells,
        "hasJanuary": has_january,
        "contentSha256": content_sha,
        "sourceLedgerVersion": manifest.get("sourceLedgerVersion"),
        "sourceLedgerSha256": manifest.get("sourceLedgerSha256"),
        "payloadFileSha256": _sha256_file(payload_path),
        "fenMatches": fen_ok,
        "ackDeliveredVerified": ack_delivered,
        "ackPath": ack_path,
        "isVerifiedV41": is_v41,
        "completeWindow": bool(
            lo == PRODUCTION_DATE_LO and hi == PRODUCTION_DATE_HI and n_cells == PRODUCTION_NCELLS and not has_january
        ),
        "handable": handable,
        "reasons": reasons,
    }
