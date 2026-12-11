"""Read-only weidian delivery ACK evaluation + safe PENDING clear.

Compatible with:
- New: outbox/acks/<batch>.json (payloadFileSha256/payloadHash, vpsWritten,
  transportIdempotencyKey, readbackMatched bool, already_applied+deliveredAt null)
- Legacy: delivery/acks/<batch>.json and delivery/acks.jsonl
  (payloadSha256, postedThisDelivery, readbackMatched int cell count)

Never POSTs, never rewrites strategy source / TTL. Clears PENDING_DELIVERY only when
ACK proves the *same* pending batch was successfully verified.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .weidian_export import inbox_root

SUCCESS_STATUSES = frozenset({"delivered", "delivered_verified", "already_applied"})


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


def read_pending_batch_id(root: Path | None = None) -> str | None:
    root = root or inbox_root()
    p = root / "outbox" / "PENDING_DELIVERY"
    if not p.is_file():
        return None
    text = p.read_text(encoding="utf-8").strip()
    return text or None


def load_source_identity(root: Path | None = None, *, batch_id: str | None = None) -> dict[str, Any]:
    """Identity of current (or named incoming) batch for matching."""
    root = root or inbox_root()
    if batch_id:
        base = root / "incoming" / batch_id
        if not base.is_dir():
            base = root / "current"
    else:
        base = root / "current"
    manifest = _load_json(base / "MANIFEST.json") or {}
    payload_path = base / "weidian_final_price_batch.json"
    payload_file_sha = _sha256_file(payload_path)
    wire = _load_json(payload_path) or {}
    return {
        "batchId": batch_id or manifest.get("batchId") or (base.name if base.name != "current" else None),
        "contentSha256": manifest.get("contentSha256"),
        "sourceLedgerVersion": manifest.get("sourceLedgerVersion"),
        "sourceLedgerSha256": manifest.get("sourceLedgerSha256"),
        "payloadFileSha256": payload_file_sha,
        "idempotencyKey": wire.get("idempotencyKey"),
        "nCells": manifest.get("nCells"),
        "manifestPath": str(base / "MANIFEST.json"),
        "payloadPath": str(payload_path),
        "readyPresent": (base / "READY").is_file(),
    }


def discover_ack_paths(root: Path | None = None, *, batch_id: str | None = None) -> list[Path]:
    root = root or inbox_root()
    paths: list[Path] = []
    # Prefer new outbox acks
    new_dir = root / "outbox" / "acks"
    old_dir = root / "delivery" / "acks"
    if batch_id:
        for d in (new_dir, old_dir):
            p = d / f"{batch_id}.json"
            if p.is_file():
                paths.append(p)
    else:
        for d in (new_dir, old_dir):
            if d.is_dir():
                paths.extend(sorted(d.glob("*.json")))
    return paths


def _ack_payload_file_hash(ack: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (hash, field_used). Prefer payloadFileSha256 (file bytes).

    payloadHash may have different semantics on peer side — only use it when
    payloadFileSha256 is absent; never require payloadHash to agree when
    payloadFileSha256 already matches source file bytes. Legacy payloadSha256
    is treated as file-bytes when present without payloadFileSha256.
    """
    v = ack.get("payloadFileSha256")
    if isinstance(v, str) and len(v) >= 32:
        return v, "payloadFileSha256"
    v = ack.get("payloadSha256")
    if isinstance(v, str) and len(v) >= 32:
        return v, "payloadSha256"
    v = ack.get("payloadHash")
    if isinstance(v, str) and len(v) >= 32:
        return v, "payloadHash_fallback"
    return None, None


def _ack_content_hash(ack: dict[str, Any]) -> str | None:
    for k in ("contentSha256", "contentHash"):
        v = ack.get(k)
        if isinstance(v, str) and len(v) >= 32:
            return v
    return None


def _readback_ok(ack: dict[str, Any], *, expected_cells: int | None) -> tuple[bool, str]:
    """Strict readbackMatched handling.

    - bool True → ok (not treated as integer 1)
    - int N → ok only if N == expected_cells (legacy count schema) and N >= 1
    - str / other → not ok
    """
    rm = ack.get("readbackMatched")
    cell = ack.get("cellCheck") if isinstance(ack.get("cellCheck"), dict) else {}
    if isinstance(rm, bool):
        if rm is not True:
            return False, "readbackMatched_bool_false"
        # Optional reinforce with cellCheck when present
        if cell:
            exp = cell.get("expected")
            matched = cell.get("matched")
            if isinstance(exp, int) and isinstance(matched, int):
                if matched != exp or (expected_cells is not None and exp != expected_cells):
                    return False, "cellCheck_mismatch_with_bool_true"
                if cell.get("missing") not in (0, None) or cell.get("mismatched") not in (0, None):
                    return False, "cellCheck_nonzero_gap"
        return True, "readbackMatched_bool_true"
    if isinstance(rm, int) and not isinstance(rm, bool):
        # Legacy: readbackMatched == 88 (cell count). Never confuse with bool.
        exp = None
        if isinstance(cell.get("expected"), int):
            exp = cell["expected"]
        elif isinstance(expected_cells, int):
            exp = expected_cells
        if exp is None:
            return False, "legacy_readbackMatched_int_but_no_expected_cells"
        if rm == exp and rm >= 1:
            if isinstance(cell.get("matched"), int) and cell["matched"] != rm:
                return False, "legacy_int_vs_cellCheck_matched_disagree"
            return True, "readbackMatched_legacy_cell_count"
        return False, f"legacy_readbackMatched_int_{rm}_!=_expected_{exp}"
    return False, f"readbackMatched_unsupported_type_{type(rm).__name__}"


def evaluate_ack(
    ack: dict[str, Any],
    *,
    source: dict[str, Any],
    pending_batch_id: str | None,
) -> dict[str, Any]:
    """Return desensitized evaluation dict (no tokens)."""
    reasons: list[str] = []
    missing: list[str] = []

    status = ack.get("status")
    source_batch = ack.get("sourceBatchId")
    if not isinstance(source_batch, str) or not source_batch:
        missing.append("sourceBatchId")
    if status not in SUCCESS_STATUSES:
        reasons.append(f"status_not_success:{status!r}")

    # Identity matches against source batch
    src_batch = source.get("batchId")
    if source_batch and src_batch and source_batch != src_batch:
        reasons.append("sourceBatchId_ne_source_batchId")

    # Content / ledger
    ack_content = _ack_content_hash(ack)
    if not ack_content:
        missing.append("contentSha256|contentHash")
    elif source.get("contentSha256") and ack_content != source["contentSha256"]:
        reasons.append("contentSha256_mismatch")

    ack_ledger_ver = ack.get("sourceLedgerVersion")
    if ack_ledger_ver is None:
        missing.append("sourceLedgerVersion")
    elif source.get("sourceLedgerVersion") is not None and ack_ledger_ver != source["sourceLedgerVersion"]:
        reasons.append("sourceLedgerVersion_mismatch")

    ack_ledger_sha = ack.get("sourceLedgerSha256")
    if not isinstance(ack_ledger_sha, str):
        missing.append("sourceLedgerSha256")
    elif source.get("sourceLedgerSha256") and ack_ledger_sha != source["sourceLedgerSha256"]:
        reasons.append("sourceLedgerSha256_mismatch")

    # Payload file hash — compare only to file bytes sha (not contentSha256)
    ack_payload, payload_field = _ack_payload_file_hash(ack)
    if not ack_payload:
        missing.append("payloadFileSha256|payloadHash|payloadSha256")
    elif source.get("payloadFileSha256") and ack_payload != source["payloadFileSha256"]:
        # If peer's payloadHash differs semantically, try dedicated file field first already;
        # mismatch here means the chosen field does not match our file bytes.
        reasons.append(f"payload_file_hash_mismatch_via_{payload_field}")

    rb_ok, rb_note = _readback_ok(ack, expected_cells=source.get("nCells") if isinstance(source.get("nCells"), int) else None)
    if not rb_ok:
        reasons.append(rb_note)

    # already_applied may have deliveredAt null — require ackedAt or verifiedAt
    delivered_at = ack.get("deliveredAt")
    verified_at = ack.get("verifiedAt") or ack.get("ackedAt")
    if status == "already_applied" and delivered_at is None:
        if not isinstance(verified_at, str) or not verified_at:
            missing.append("ackedAt|verifiedAt_for_already_applied")
    elif status in ("delivered", "delivered_verified"):
        if not (isinstance(delivered_at, str) and delivered_at) and not (isinstance(verified_at, str) and verified_at):
            missing.append("deliveredAt|verifiedAt_for_delivered")

    # Insufficient fields → cannot invent success
    if missing:
        return {
            "ok": False,
            "decision": "insufficient_fields",
            "missingFields": missing,
            "reasons": reasons,
            "sourceBatchId": source_batch,
            "status": status,
            "readbackMatchedType": type(ack.get("readbackMatched")).__name__,
            "pendingBatchId": pending_batch_id,
            "wouldClearPending": False,
        }

    if reasons:
        return {
            "ok": False,
            "decision": "mismatch_or_not_success",
            "missingFields": [],
            "reasons": reasons,
            "sourceBatchId": source_batch,
            "status": status,
            "readbackMatchedType": type(ack.get("readbackMatched")).__name__,
            "pendingBatchId": pending_batch_id,
            "wouldClearPending": False,
            "verifiedAt": verified_at,
            "deliveredAt": delivered_at,
            "vpsBatchId": ack.get("vpsBatchId"),
            "vpsWritten": ack.get("vpsWritten") if "vpsWritten" in ack else None,
            "postedThisDelivery": ack.get("postedThisDelivery") if "postedThisDelivery" in ack else None,
        }

    # Race: only clear if PENDING points at this same batch
    can_clear = bool(pending_batch_id) and pending_batch_id == source_batch
    race = False
    if pending_batch_id and pending_batch_id != source_batch:
        race = True

    return {
        "ok": True,
        "decision": "verified_success",
        "missingFields": [],
        "reasons": [],
        "sourceBatchId": source_batch,
        "status": status,
        "readbackMatchedType": type(ack.get("readbackMatched")).__name__,
        "pendingBatchId": pending_batch_id,
        "wouldClearPending": can_clear,
        "pendingRaceOldAck": race,
        "verifiedAt": verified_at,
        "deliveredAt": delivered_at,
        "vpsBatchId": ack.get("vpsBatchId"),
        "vpsWritten": ack.get("vpsWritten") if "vpsWritten" in ack else None,
        "postedThisDelivery": ack.get("postedThisDelivery") if "postedThisDelivery" in ack else None,
        "transportIdempotencyKey": ack.get("transportIdempotencyKey") or ack.get("sourceIdempotencyKey"),
        "matched": {
            "contentSha256": True,
            "sourceLedgerVersion": True,
            "sourceLedgerSha256": True,
            "payloadFileSha256": True,
        },
    }


def evaluate_inbox(root: Path | None = None) -> dict[str, Any]:
    root = root or inbox_root()
    pending = read_pending_batch_id(root)
    # Evaluate against pending batch if present, else current
    target_batch = pending
    source = load_source_identity(root, batch_id=target_batch)
    # If pending points to missing incoming, still try current for reporting
    if pending and not (root / "incoming" / pending).is_dir():
        source_current = load_source_identity(root)
        source = {**source_current, "batchId": pending, "pendingIncomingMissing": True}

    ack_paths = discover_ack_paths(root, batch_id=pending) if pending else discover_ack_paths(root)
    # Also always consider ACK for current batchId
    cur_id = (load_source_identity(root).get("batchId"))
    if cur_id:
        for p in discover_ack_paths(root, batch_id=cur_id):
            if p not in ack_paths:
                ack_paths.append(p)

    evaluations = []
    best = None
    for path in ack_paths:
        ack = _load_json(path)
        if not ack:
            evaluations.append({"ackPath": str(path), "ok": False, "decision": "unreadable_ack"})
            continue
        # Match source identity to ACK's claimed batch when possible
        src_for_ack = load_source_identity(root, batch_id=ack.get("sourceBatchId") if isinstance(ack.get("sourceBatchId"), str) else None)
        ev = evaluate_ack(ack, source=src_for_ack, pending_batch_id=pending)
        ev["ackPath"] = str(path)
        ev["ackSchema"] = ack.get("ackSchema")
        evaluations.append(ev)
        if ev.get("ok") and (best is None or ev.get("wouldClearPending")):
            best = ev

    return {
        "inboxRoot": str(root),
        "pendingBatchId": pending,
        "pendingPresent": pending is not None,
        "source": {
            "batchId": source.get("batchId"),
            "contentSha256": source.get("contentSha256"),
            "sourceLedgerVersion": source.get("sourceLedgerVersion"),
            "sourceLedgerSha256": source.get("sourceLedgerSha256"),
            "payloadFileSha256": source.get("payloadFileSha256"),
            "nCells": source.get("nCells"),
            "readyPresent": source.get("readyPresent"),
        },
        "evaluations": evaluations,
        "best": best,
        "summaryDecision": (
            "clearable" if best and best.get("wouldClearPending")
            else "verified_no_pending" if best and best.get("ok") and not pending
            else "pending_unacked" if pending and not (best and best.get("ok"))
            else "idle_or_unknown"
        ),
        "closedLoop": False,
        "note": "ACK verify only; transport auto-delivery may still be blocked on peer side.",
    }


def clear_pending_if_safe(root: Path | None = None, *, dry_run: bool = True) -> dict[str, Any]:
    """Clear outbox/PENDING_DELIVERY only when a matching success ACK exists for that batch."""
    root = root or inbox_root()
    report = evaluate_inbox(root)
    pending = report.get("pendingBatchId")
    best = report.get("best")
    out = {
        "dryRun": dry_run,
        "cleared": False,
        "pendingBatchId": pending,
        "summaryDecision": report.get("summaryDecision"),
        "best": best,
        "closedLoop": False,
    }
    if not pending:
        out["decision"] = "no_pending"
        return out
    if not best or not best.get("ok"):
        out["decision"] = "no_verified_success_ack"
        return out
    if best.get("pendingRaceOldAck"):
        out["decision"] = "race_ack_batch_ne_pending"
        return out
    if not best.get("wouldClearPending"):
        out["decision"] = "ack_ok_but_not_for_pending"
        return out
    if dry_run:
        out["decision"] = "would_clear"
        return out
    pending_path = root / "outbox" / "PENDING_DELIVERY"
    # Re-read to avoid TOCTOU clearing a newer pending
    current = read_pending_batch_id(root)
    if current != pending:
        out["decision"] = "pending_changed_underfoot"
        out["pendingNow"] = current
        return out
    if best.get("sourceBatchId") != current:
        out["decision"] = "refuse_clear_batch_mismatch"
        return out
    try:
        pending_path.unlink()
    except FileNotFoundError:
        out["decision"] = "pending_already_absent"
        return out
    out["cleared"] = True
    out["decision"] = "cleared"
    return out
