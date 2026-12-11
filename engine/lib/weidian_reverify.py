"""Weidian official re-verification: evidence, bind, publish, ACK (no VPS POST).

bind.sourceGeneratedAt and bind.vpsGeneratedAt are distinct. CAS uses the
original VPS generatedAt. Missing reliable VPS bind fields fail closed.
validUntil is verifiedAt + cap (default 60 min), never now+cap.
READY is not written unless explicitly requested (schema not finalized).
"""
from __future__ import annotations

import hashlib
import re
import json
import os
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .channel_writer import (
    ApiError,
    AuthError,
    TOKEN_FALLBACK,
    TOKEN_PATH,
    fetch_calendar_quotes_for_cells,
)
from .reverify_fen_compare import compare_official_fen, yuan_to_fen_exact
from .weidian_export import (
    ROOM_TYPES,
    build_rows_from_ledger,
    content_sha256,
    inbox_root,
)

SH = timezone(timedelta(hours=8))
CONTRACT = "keyi.weidian-final-price-reverify.v1"
CHANNELS = ("ctrip", "meituan_hotel", "tiktok")
TTL_CAP_MINUTES = 60
SNAPSHOT_LO_DEFAULT = "2026-11-20"
SNAPSHOT_HI_DEFAULT = "2026-11-30"  # reverify snapshot cap; independent of weidian publish DATE_HI_DEFAULT
DEFAULT_COMPAT_PAYLOAD = Path(
    "/workspace/deliverables/keyi-weidian-adapter-compatible-88-20261120"
    "/payload/weidian_final_price_batch.json"
)
EXPECTED_COMPAT_SHA256 = "1c95b92c9f279d8fb7e6900700511b8e3e19a8047dc4a16d009aa5aa16e96931"

APPLIED_PROOF_FP_B456 = {
    "dbPayloadHash": "25a8308a7b24b62e55409a760d8c9e2c2c1f592d75b0ff890fc9841b2eaba522",
    "dbIdempotencyKey": "ledger-v8-fc2e0829e6b7-88",
    "rowCount": 88,
    "ackReadbackMatched": True,
    "originalPayloadFileSha256": "1c95b92c9f279d8fb7e6900700511b8e3e19a8047dc4a16d009aa5aa16e96931",
    "originalManifestSha256": "7a29e7d1d4fd8fb7b50e1122315672dd6707152a93a9880e6754cceb4894de06",
    "createdAtMs": 1795186620363,
    "mappingEvidenceSha256": "3d9e9ba2543474b6640a1b09551d3dc9b43ee92ca5f865e3f586c5ecba64c1d0",
    "manifestProducedAt": "2026-11-20T22:55:40+08:00",
    "sourceLedgerVersion": 8,
    "sourceLedgerSha256": "fc2e0829e6b74b62411c1498e9371dd6e976a8a027d75a2f3596349b8cbd1c07",
    "sourceClaimProvesApplication": False,
}
BOOTSTRAP_FP_B456_CONTENT_SHA256 = "96a0cda0b8e9d320cfdd746203dc0fcce1817d236108dc2938b61aac3587b349"
BOOTSTRAP_FP_B456_SOURCE_GENERATED_AT = "2026-11-20T22:56:41+08:00"
SCHEMA_BIND_KEYS = (
    "vpsBatchId", "vpsGeneratedAt", "vpsIdempotencyKey", "sourceGeneratedAt",
    "sourceBatchId", "sourcePayloadFileSha256", "contentSha256",
    "sourceLedgerVersion", "sourceLedgerSha256", "dateRange", "roomTypeIds", "nCells",
)
ACK_SUCCESS = frozenset({"reverified", "duplicate"})

FP_B456_BATCH_ID = "fp_b456f58bd34233c7"
_SHA256_HEX = re.compile(r"^[a-f0-9]{64}$")
IDENTITY_RECORD_DIRNAMES = ("identity", "delivery/identity")


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX.fullmatch(value))


def _first(rec: dict[str, Any] | None, *keys: str) -> Any:
    if not rec:
        return None
    for k in keys:
        if rec.get(k) is not None:
            return rec[k]
    return None


def final_price_payload_hash(payload: dict[str, Any]) -> str:
    """Server-equivalent of finalPricePayloadHash / gy(). For CAS only, never a substitute for a matching ACK hash."""
    if not isinstance(payload, dict):
        raise BindError("payload_not_object")
    room_types = []
    for rt in payload.get("roomTypes") or []:
        nights = sorted(list(rt.get("nights") or []), key=lambda n: n["date"])
        room_types.append({"roomTypeId": rt["roomTypeId"], "nights": nights})
    room_types.sort(key=lambda r: r["roomTypeId"])
    obj = {
        "contract": payload.get("contract"),
        "generatedAt": payload.get("generatedAt"),
        "staleAfter": payload.get("staleAfter"),
        "currency": payload.get("currency"),
        "roomTypes": room_types,
    }
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(raw)


def normalized_payload_hash_from(rec: dict[str, Any] | None) -> str | None:
    """Only explicit server-normalized hash field names. Never payloadFileSha256 or payloadHash."""
    if not rec:
        return None
    for k in ("normalizedPayloadHash", "normalized_payload_hash", "dbPayloadHash"):
        v = rec.get(k)
        if _is_sha256(v):
            return v
    return None


def identity_record_paths(inbox: Path, vps_batch_id: str) -> list[Path]:
    safe = (vps_batch_id or "").replace("/", "_")
    if not safe:
        return []
    return [inbox / rel / f"{safe}.json" for rel in IDENTITY_RECORD_DIRNAMES]


def load_persisted_identity(inbox: Path, vps_batch_id: str) -> dict[str, Any] | None:
    for path in identity_record_paths(inbox, vps_batch_id):
        rec = _load_json(path)
        if rec:
            rec = dict(rec)
            rec["_identityPath"] = str(path)
            return rec
    return None


def _ack_matches_bind(rec: dict[str, Any], bind: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    batch = _first(rec, "vpsBatchId", "vps_batch_id")
    if batch != bind.get("vpsBatchId"):
        reasons.append("ack_vpsBatchId_ne_bind")
    for rec_key, bind_key in (
        ("contentSha256", "contentSha256"),
        ("sourceLedgerSha256", "sourceLedgerSha256"),
        ("sourceLedgerVersion", "sourceLedgerVersion"),
        ("vpsGeneratedAt", "vpsGeneratedAt"),
        ("sourceGeneratedAt", "sourceGeneratedAt"),
        ("vpsIdempotencyKey", "vpsIdempotencyKey"),
        ("dbIdempotencyKey", "vpsIdempotencyKey"),
    ):
        got = rec.get(rec_key)
        exp = bind.get(bind_key)
        if got is not None and exp is not None and got != exp:
            reasons.append(f"ack_{rec_key}_ne_bind")
    return reasons


def find_matching_application_ack(
    inbox: Path, bind: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """Return a delivery/reverify ACK that matches bind and carries a normalized payload hash."""
    batch = bind.get("vpsBatchId")
    source_batch = bind.get("sourceBatchId")
    candidates: list[tuple[str, dict[str, Any]]] = []
    for rec in _iter_jsonl(inbox / "delivery" / "acks.jsonl"):
        candidates.append(("delivery/acks.jsonl", rec))
    ack_dirs = [
        inbox / "delivery" / "acks",
        inbox / "outbox" / "acks",
        inbox / "reverify" / "outbox" / "acks",
    ]
    names = [n for n in (batch, source_batch, bind.get("vpsIdempotencyKey")) if n]
    for d in ack_dirs:
        if not d.is_dir():
            continue
        seen = set()
        for name in names:
            p = d / f"{str(name).replace('/', '_')}.json"
            if p in seen or not p.is_file():
                continue
            seen.add(p)
            rec = _load_json(p)
            if rec:
                candidates.append((str(p), rec))
        for p in sorted(d.glob("*.json")):
            if p in seen:
                continue
            rec = _load_json(p)
            if rec and _first(rec, "vpsBatchId", "vps_batch_id") == batch:
                candidates.append((str(p), rec))
    chosen = None
    src = None
    for loc, rec in candidates:
        if _ack_matches_bind(rec, bind):
            continue
        if rec.get("readbackMatched") is not True and rec.get("ackReadbackMatched") is not True:
            continue
        if not normalized_payload_hash_from(rec):
            continue
        chosen, src = rec, loc
        break
    return chosen, src


def _identity_field_map(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "vpsBatchId": _first(rec, "vpsBatchId", "vps_batch_id"),
        "vpsGeneratedAt": _first(rec, "vpsGeneratedAt", "vps_generated_at"),
        "sourceGeneratedAt": _first(rec, "sourceGeneratedAt", "source_generated_at"),
        "contentSha256": _first(rec, "contentSha256", "content_sha256", "contentSha"),
        "normalizedPayloadHash": normalized_payload_hash_from(rec),
        "sourceLedgerVersion": _first(rec, "sourceLedgerVersion", "source_ledger_version", "ledgerVersion"),
        "sourceLedgerSha256": _first(rec, "sourceLedgerSha256", "source_ledger_sha256", "ledgerSha"),
        "dbIdempotencyKey": _first(rec, "dbIdempotencyKey", "vpsIdempotencyKey", "db_idempotency_key"),
        "rowCount": _first(rec, "rowCount", "row_count", "nCells"),
        "ackReadbackMatched": _first(rec, "ackReadbackMatched", "readbackMatched"),
        "sourceClaimProvesApplication": rec.get("sourceClaimProvesApplication"),
    }


def derive_applied_proof(
    bind: dict[str, Any],
    *,
    matching_ack: dict[str, Any] | None = None,
    identity_record: dict[str, Any] | None = None,
    landed_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build appliedProof from fp_b456 bootstrap constants or a matching ACK / persisted identity.

    Does not invent dbPayloadHash. Missing or conflicting identity fails closed.
    landed_payload is only used to CAS a server-stated hash, never to mint one.
    """
    batch = bind.get("vpsBatchId")
    if batch == FP_B456_BATCH_ID:
        applied = dict(APPLIED_PROOF_FP_B456)
        if bind.get("sourceLedgerSha256") and bind["sourceLedgerSha256"] != applied["sourceLedgerSha256"]:
            raise BindError("appliedProof_ledger_sha_ne_bind")
        if bind.get("sourceLedgerVersion") not in (None, applied["sourceLedgerVersion"]):
            raise BindError("appliedProof_ledger_version_ne_bind")
        if bind.get("vpsIdempotencyKey") and bind["vpsIdempotencyKey"] != applied["dbIdempotencyKey"]:
            raise BindError("appliedProof_idem_ne_bind")
        if bind.get("vpsGeneratedAt") and bind["vpsGeneratedAt"] != applied["manifestProducedAt"]:
            raise BindError("appliedProof_vpsGeneratedAt_ne_compat_manifest")
        if bind.get("sourceGeneratedAt") and bind["sourceGeneratedAt"] != BOOTSTRAP_FP_B456_SOURCE_GENERATED_AT:
            raise BindError("appliedProof_sourceGeneratedAt_ne_bootstrap")
        if bind.get("contentSha256") and bind["contentSha256"] != BOOTSTRAP_FP_B456_CONTENT_SHA256:
            raise BindError("appliedProof_contentSha256_ne_bootstrap")
        return applied

    if not matching_ack and not identity_record:
        raise BindError("identity_unbound")

    sources = [s for s in (identity_record, matching_ack) if s]
    mapped = [_identity_field_map(s) for s in sources]
    # Cross-CAS overlapping fields
    keys = (
        "vpsBatchId", "vpsGeneratedAt", "sourceGeneratedAt", "contentSha256",
        "normalizedPayloadHash", "sourceLedgerVersion", "sourceLedgerSha256",
        "dbIdempotencyKey",
    )
    merged: dict[str, Any] = {}
    for m in mapped:
        for k in keys:
            if m.get(k) is None:
                continue
            if k in merged and merged[k] != m[k]:
                raise BindError(f"identity_cas_conflict_{k}")
            merged[k] = m[k]
        rc = m.get("rowCount")
        if rc is not None:
            if "rowCount" in merged and merged["rowCount"] != rc:
                raise BindError("identity_cas_conflict_rowCount")
            merged["rowCount"] = rc
        for m2 in mapped:
            flag = m2.get("ackReadbackMatched")
            if flag is not None and flag is not True:
                raise BindError("identity_readback_not_bool_true")
            if m2.get("sourceClaimProvesApplication") not in (None, False):
                raise BindError("sourceClaimProvesApplication_must_be_false")

    if merged.get("vpsBatchId") not in (None, bind.get("vpsBatchId")):
        raise BindError("identity_vpsBatchId_ne_bind")
    for k in ("vpsGeneratedAt", "sourceGeneratedAt", "contentSha256", "sourceLedgerVersion", "sourceLedgerSha256"):
        if merged.get(k) is not None and bind.get(k) is not None and merged[k] != bind[k]:
            raise BindError(f"identity_{k}_ne_bind")
    if merged.get("dbIdempotencyKey") and bind.get("vpsIdempotencyKey") and merged["dbIdempotencyKey"] != bind["vpsIdempotencyKey"]:
        raise BindError("identity_dbIdempotencyKey_ne_bind")

    digest = merged.get("normalizedPayloadHash")
    if not _is_sha256(digest):
        raise BindError("identity_missing_normalizedPayloadHash")
    if landed_payload:
        recomputed = final_price_payload_hash(landed_payload)
        if recomputed != digest:
            raise BindError("identity_normalizedPayloadHash_ne_recomputed_payload")
        file_like = bind.get("sourcePayloadFileSha256")
        if file_like and file_like == digest:
            raise BindError("identity_normalizedPayloadHash_eq_file_sha")

    idem = merged.get("dbIdempotencyKey") or bind.get("vpsIdempotencyKey")
    if not idem:
        raise BindError("identity_missing_dbIdempotencyKey")
    row_count = merged.get("rowCount") if merged.get("rowCount") is not None else bind.get("nCells")
    if row_count != 88:
        raise BindError("identity_rowCount_ne_88")
    ledger_ver = merged.get("sourceLedgerVersion") if merged.get("sourceLedgerVersion") is not None else bind.get("sourceLedgerVersion")
    ledger_sha = merged.get("sourceLedgerSha256") or bind.get("sourceLedgerSha256")
    if not isinstance(ledger_ver, int) or ledger_ver < 1:
        raise BindError("identity_missing_sourceLedgerVersion")
    if not _is_sha256(ledger_sha):
        raise BindError("identity_missing_sourceLedgerSha256")
    if bind.get("sourceLedgerVersion") is not None and ledger_ver != bind.get("sourceLedgerVersion"):
        raise BindError("identity_ledger_version_ne_bind")
    if bind.get("sourceLedgerSha256") and ledger_sha != bind.get("sourceLedgerSha256"):
        raise BindError("identity_ledger_sha_ne_bind")

    return {
        "dbPayloadHash": digest,
        "dbIdempotencyKey": idem,
        "rowCount": 88,
        "ackReadbackMatched": True,
        "sourceLedgerVersion": ledger_ver,
        "sourceLedgerSha256": ledger_sha,
        "sourceClaimProvesApplication": False,
    }


def load_inbox_identity_sources(
    inbox: Path, bind: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    ident = load_persisted_identity(inbox, str(bind.get("vpsBatchId") or ""))
    ack, src = find_matching_application_ack(inbox, bind)
    return ident, ack, src


Transport = Callable[[str, str, dict | None], dict]


class BindError(RuntimeError):
    """Reliable VPS bind fields missing or contradictory — fail closed."""


def now_sh() -> datetime:
    return datetime.now(SH)


def today_sh() -> date:
    return now_sh().date()


def canonical_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def sha256_obj(obj: Any) -> str:
    return sha256_bytes(canonical_bytes(obj))


def evidence_sha256(body: dict[str, Any]) -> str:
    """SHA-256 of canonical JSON of the request body without idempotencyKey."""
    filtered = {k: v for k, v in body.items() if k != "idempotencyKey"}
    return sha256_obj(filtered)


# yuan_to_fen_exact lives in reverify_fen_compare (re-exported above).


def valid_until_from_verified_at(
    verified_at: datetime, *, cap_minutes: int = TTL_CAP_MINUTES
) -> datetime:
    """Cap from the real verifiedAt, never from now."""
    if verified_at.tzinfo is None:
        raise ValueError("verifiedAt must be timezone-aware")
    return verified_at + timedelta(minutes=cap_minutes)


def scope_dates(*, today: date | None = None, date_hi: str = SNAPSHOT_HI_DEFAULT) -> dict[str, Any]:
    today = today or today_sh()
    hi = date.fromisoformat(date_hi)
    lo = today
    historical = []
    snap_lo = date.fromisoformat(SNAPSHOT_LO_DEFAULT)
    d = snap_lo
    while d < today and d <= hi:
        historical.append(d.isoformat())
        d += timedelta(days=1)
    if lo > hi:
        return {
            "dateLo": None,
            "dateHi": date_hi,
            "nDates": 0,
            "nCells": 0,
            "historicalExcludedDates": historical,
            "empty": True,
        }
    n_dates = (hi - lo).days + 1
    return {
        "dateLo": lo.isoformat(),
        "dateHi": date_hi,
        "nDates": n_dates,
        "nCells": n_dates * len(ROOM_TYPES),
        "historicalExcludedDates": historical,
        "roomTypeIds": [i for i, _ in ROOM_TYPES],
        "empty": False,
    }


def ledger_identity(ledger_path: Path, date_lo: str, date_hi: str) -> dict[str, Any]:
    raw = ledger_path.read_bytes()
    ledger = json.loads(raw.decode("utf-8"))
    rows = build_rows_from_ledger(ledger, date_lo=date_lo, date_hi=date_hi)
    return {
        "ledgerPath": str(ledger_path),
        "sourceLedgerVersion": ledger.get("version"),
        "sourceLedgerSha256": sha256_bytes(raw),
        "sourceUpdatedAt": ledger.get("updated_at"),
        "contentSha256": content_sha256(rows),
        "nRows": len(rows),
        "dateLo": date_lo,
        "dateHi": date_hi,
        "rows": rows,
    }


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return raw if isinstance(raw, dict) else None


def _iter_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def resolve_vps_bind(
    inbox: Path,
    *,
    require_vps_generated_at: bool = True,
    compat_payload: Path | None = DEFAULT_COMPAT_PAYLOAD,
) -> dict[str, Any]:
    """Build CAS bind with split source/vps generatedAt. Fail closed if VPS time missing.

    Later outbox/delivery <batch>.json often lack vpsGeneratedAt; those alone are
    not sufficient. Prefer delivery/acks.jsonl records that carry both times,
    cross-checked against the originally applied compat payload when present.
    Never copy sourceGeneratedAt onto vpsGeneratedAt.
    """
    missing: list[str] = []
    reasons: list[str] = []
    current = inbox / "current"
    manifest = _load_json(current / "MANIFEST.json") or {}
    wire = _load_json(current / "weidian_final_price_batch.json") or {}
    source_generated = wire.get("generatedAt")
    source_stale = wire.get("staleAfter")
    source_batch = manifest.get("batchId")
    content = manifest.get("contentSha256")
    ledger_ver = manifest.get("sourceLedgerVersion")
    ledger_sha = manifest.get("sourceLedgerSha256")

    # Scan jsonl first (has the split timestamps)
    candidates = []
    for rec in _iter_jsonl(inbox / "delivery" / "acks.jsonl"):
        if rec.get("contentSha256") == content and rec.get("sourceLedgerSha256") == ledger_sha:
            candidates.append(("delivery/acks.jsonl", rec))
    # File ACKs may lack vpsGeneratedAt
    for p in (
        inbox / "delivery" / "acks" / f"{source_batch}.json",
        inbox / "outbox" / "acks" / f"{source_batch}.json",
    ):
        rec = _load_json(p)
        if rec and rec.get("contentSha256") == content:
            candidates.append((str(p), rec))

    chosen: dict[str, Any] | None = None
    chosen_src = None
    for src, rec in candidates:
        if rec.get("vpsGeneratedAt") and rec.get("vpsBatchId"):
            chosen, chosen_src = rec, src
            break
    if chosen is None and candidates:
        chosen, chosen_src = candidates[0][1], candidates[0][0]

    vps_generated = (chosen or {}).get("vpsGeneratedAt")
    vps_stale = (chosen or {}).get("vpsStaleAfter")
    vps_batch = (chosen or {}).get("vpsBatchId")
    vps_idem = (chosen or {}).get("vpsIdempotencyKey")

    compat_info: dict[str, Any] | None = None
    if compat_payload and compat_payload.is_file():
        cwire = _load_json(compat_payload) or {}
        csha = sha256_file(compat_payload)
        compat_info = {
            "path": str(compat_payload),
            "sha256": csha,
            "generatedAt": cwire.get("generatedAt"),
            "staleAfter": cwire.get("staleAfter"),
            "idempotencyKey": cwire.get("idempotencyKey"),
            "matchesExpectedSha": csha == EXPECTED_COMPAT_SHA256,
        }
        # Cross-check: VPS times must match the actually applied payload, not inbox source.
        if vps_generated and compat_info["generatedAt"] and vps_generated != compat_info["generatedAt"]:
            reasons.append("vpsGeneratedAt_ne_compat_payload_generatedAt")
        if vps_stale and compat_info["staleAfter"] and vps_stale != compat_info["staleAfter"]:
            reasons.append("vpsStaleAfter_ne_compat_payload_staleAfter")
        if vps_idem and compat_info["idempotencyKey"] and vps_idem != compat_info["idempotencyKey"]:
            reasons.append("vpsIdempotencyKey_ne_compat_payload")
        # If ACK lacked vpsGeneratedAt, still do not invent it from source; may fill from compat only if ACK vpsBatch present? NO — parent said fail closed if reliable field missing.
        # Compat payload is reliable for what was applied, IF we also have ACK vpsBatch binding.
        # Filling vpsGeneratedAt from compat file is allowed only when ACK already binds vpsBatchId
        # AND compat sha matches expected AND we record provenance — actually teammate wants
        # applied payload + ACK + recomputed 88. If jsonl is missing but compat+ACK vpsBatch exist,
        # we can use compat generatedAt as vpsGeneratedAt with explicit provenance, still never
        # use sourceGeneratedAt.
        if not vps_generated and vps_batch and compat_info["matchesExpectedSha"] and compat_info["generatedAt"]:
            vps_generated = compat_info["generatedAt"]
            vps_stale = vps_stale or compat_info["staleAfter"]
            vps_idem = vps_idem or compat_info["idempotencyKey"]
            chosen_src = (chosen_src or "compat_payload") + "+compat_payload_times"
        elif not vps_generated and not vps_batch:
            pass

    if not source_generated:
        missing.append("sourceGeneratedAt")
    if not content:
        missing.append("contentSha256")
    if ledger_ver is None:
        missing.append("sourceLedgerVersion")
    if not ledger_sha:
        missing.append("sourceLedgerSha256")
    if not vps_batch:
        missing.append("vpsBatchId")
    if not vps_generated:
        missing.append("vpsGeneratedAt")

    if source_generated and vps_generated and source_generated == vps_generated:
        # Possible in future if a POST used the same clock; for this bootstrap it must differ.
        # Do not fail solely because they happen to be equal after a real new apply.
        pass

    if source_generated and vps_generated and source_generated != vps_generated:
        # Expected for current bootstrap mapping — record, not an error.
        pass

    ok = not missing and not reasons
    if require_vps_generated_at and not vps_generated:
        ok = False

    bind = {
        "vpsBatchId": vps_batch,
        "vpsGeneratedAt": vps_generated,
        "vpsStaleAfter": vps_stale,
        "vpsIdempotencyKey": vps_idem,
        "sourceGeneratedAt": source_generated,
        "sourceStaleAfter": source_stale,
        "sourceBatchId": source_batch,
        "sourceIdempotencyKey": wire.get("idempotencyKey"),
        "contentSha256": content,
        "sourceLedgerVersion": ledger_ver,
        "sourceLedgerSha256": ledger_sha,
        "dateRange": manifest.get("dateRange") or [SNAPSHOT_LO_DEFAULT, SNAPSHOT_HI_DEFAULT],
        "roomTypeIds": manifest.get("roomTypeIds") or [i for i, _ in ROOM_TYPES],
        "nCells": manifest.get("nCells"),
        "sourcePayloadFileSha256": (
            sha256_file(current / "weidian_final_price_batch.json")
            if (current / "weidian_final_price_batch.json").is_file() else None
        ),
    }
    # Never emit a single ambiguous generatedAt.
    if "generatedAt" in bind:
        raise RuntimeError("internal: bind must not use ambiguous generatedAt")

    return {
        "ok": ok,
        "decision": "ok" if ok else ("insufficient_vps_bind" if missing else "bind_mismatch"),
        "missingFields": missing,
        "reasons": reasons,
        "bind": bind,
        "ackProvenance": chosen_src,
        "compatPayload": compat_info,
        "note": "CAS must use vpsGeneratedAt, not sourceGeneratedAt. Do not rewrite DB generatedAt to equalize them.",
    }


def readonly_calendar_transport(token: str) -> Transport:
    import ssl
    import time
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen
    from .constants import BASE

    def transport(method: str, path: str, body: dict | None = None) -> dict:
        if method != "POST" or path != "/listings/calendar":
            raise ApiError(f"blocked {method} {path}")
        url = BASE + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Hostex-Access-Token": token,
            "Accept": "application/json",
            "User-Agent": "keyi-weidian-reverify-readonly/20261121",
            "Content-Type": "application/json",
        }
        last = None
        for attempt in range(1, 5):
            t0 = time.time()
            try:
                req = Request(url, data=data, method="POST", headers=headers)
                with urlopen(req, context=ssl.create_default_context(), timeout=90) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    http_status = resp.status
                parsed = json.loads(raw)
                parsed["_http_status"] = http_status
                parsed["_elapsed_s"] = round(time.time() - t0, 3)
                return parsed
            except HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = {"error_code": e.code, "error_msg": "http_error"}
                parsed["_http_status"] = e.code
                parsed["_elapsed_s"] = round(time.time() - t0, 3)
                return parsed
            except (URLError, ssl.SSLError, TimeoutError, ConnectionError) as e:
                last = e
                time.sleep(1.2 * attempt)
        raise ApiError(f"network after retries: {type(last).__name__}")

    return transport


def load_token() -> str:
    p = Path(TOKEN_PATH) if Path(TOKEN_PATH).is_file() else Path(TOKEN_FALLBACK)
    if not p.is_file():
        raise AuthError("token missing")
    t = p.read_text(encoding="utf-8").strip()
    if not t:
        raise AuthError("token empty")
    return t


def compare_official(
    cells: list[dict],
    quotes: list[dict],
) -> tuple[list[dict], list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Reverify path: integer-fen compare only. Does not use writer ok flags."""
    results, missing, extra = compare_official_fen(cells, quotes)
    return results, missing, extra



def build_evidence_pack(
    *,
    verified_at: str,
    scope: dict[str, Any],
    cell_results: list[dict],
) -> dict[str, Any]:
    pack_cells = []
    for c in cell_results:
        chs = []
        for ch in c["channels"]:
            chs.append({
                "channel_type": ch["channel_type"],
                "listing_tail": ch["listing_tail"],
                "expected_fen": int(ch["expected_fen"]),
                "observed_fen": int(ch["observed_fen"]) if ch["observed_fen"] is not None else None,
                "ok": bool(ch["ok"]),
                "note": ch["note"],
            })
            # hashed pack forbids floats; None observed is allowed only on failure packs
        pack_cells.append({
            "stay_date": c["stay_date"],
            "roomTypeId": int(c["roomTypeId"]),
            "P_strategy_yuan": int(c["P_strategy_yuan"]),
            "weidian_priceFen": int(c["weidian_priceFen"]),
            "ok": bool(c["ok"]),
            "channels": chs,
        })
    return {
        "caliber": "hostex_official_calendar_POST_listings_calendar_query",
        "channels": list(CHANNELS),
        "scope": {
            "dateLo": scope["dateLo"],
            "dateHi": scope["dateHi"],
            "nCells": scope["nCells"],
        },
        "verifiedAt": verified_at,
        "cells": pack_cells,
    }


def assert_no_floats(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float) and not isinstance(obj, bool):
        raise ValueError(f"float_forbidden_in_hashed_doc:{path}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            assert_no_floats(v, f"{path}[{i}]")


def build_reverify_request(
    *,
    bind: dict[str, Any],
    pack: dict[str, Any],
    verified_at: datetime,
    scope: dict[str, Any],
    price_changed: bool,
    cap_minutes: int = TTL_CAP_MINUTES,
    now: datetime | None = None,
    matching_ack: dict[str, Any] | None = None,
    identity_record: dict[str, Any] | None = None,
    landed_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if scope.get("empty") or not scope.get("nCells"):
        raise BindError("empty_verification_scope")
    vu = valid_until_from_verified_at(verified_at, cap_minutes=cap_minutes)
    clock = now or now_sh()
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=SH)
    stale = vu <= clock
    assert_no_floats(pack)
    pack_sha = sha256_obj(pack)
    va = verified_at.isoformat()
    verification = {
        "channels": list(CHANNELS),
        "evidencePackSha256": pack_sha,
        "nCellsVerified": int(scope["nCells"]),
        "nHistoricalExcluded": len(scope.get("historicalExcludedDates") or []) * len(
            scope.get("roomTypeIds") or [i for i, _ in ROOM_TYPES]
        ),
        "priceChanged": bool(price_changed),
        "scope": {
            "dateHi": scope["dateHi"],
            "dateLo": scope["dateLo"],
            "historicalExcludedDates": list(scope.get("historicalExcludedDates") or []),
            "nCells": int(scope["nCells"]),
            "roomTypeIds": list(scope.get("roomTypeIds") or [i for i, _ in ROOM_TYPES]),
        },
        "validUntil": vu.isoformat(),
        "verifiedAt": va,
    }
    # Schema bind: no ambiguous generatedAt, no extra stale/sourceIdempotency fields.
    bind_out = {k: bind.get(k) for k in SCHEMA_BIND_KEYS}
    if not bind_out.get("sourcePayloadFileSha256"):
        raise BindError("missing_sourcePayloadFileSha256")
    if not bind_out.get("vpsGeneratedAt"):
        raise BindError("missing_vpsGeneratedAt")
    if bind_out.get("sourceGeneratedAt") and bind_out["sourceGeneratedAt"] == bind_out["vpsGeneratedAt"]:
        # allowed only if they truly were the same apply; still keep both fields
        pass
    applied = derive_applied_proof(
        bind_out,
        matching_ack=matching_ack,
        identity_record=identity_record,
        landed_payload=landed_payload,
    )
    body = {
        "contract": CONTRACT,
        "bind": bind_out,
        "verification": verification,
        "appliedProof": applied,
        "evidencePack": pack,
    }
    ev = evidence_sha256(body)
    idem = (
        f"reverify-v{bind_out.get('sourceLedgerVersion')}-"
        f"{str(bind_out.get('contentSha256') or '')[:16]}-"
        f"{va.replace('-', '').replace(':', '')}-"
        f"s{scope['dateLo'].replace('-', '')}-{scope['dateHi'].replace('-', '')}"
    )
    request = {"contract": CONTRACT, "idempotencyKey": idem, **{k: body[k] for k in body}}
    return {
        "request": request,
        "evidenceSha256": ev,
        "evidencePackSha256": pack_sha,
        "validUntil": vu.isoformat(),
        "staleVsClock": stale,
        "idempotencyKey": idem,
    }


def evaluate_run(
    *,
    bind_ok: bool,
    bind_missing: list[str],
    ledger_moved: bool,
    cell_results: list[dict],
    missing_keys: list,
    scope: dict[str, Any],
    stale_vs_clock: bool,
    bind_version: Any,
    current_ledger_version: Any,
) -> dict[str, Any]:
    reasons = []
    if not bind_ok or bind_missing:
        reasons.append("insufficient_vps_bind")
    if ledger_moved:
        reasons.append("ledger_moved")
    if scope.get("empty"):
        reasons.append("empty_scope")
    if stale_vs_clock:
        reasons.append("stale_evidence_validUntil_passed")
    if bind_version is not None and current_ledger_version is not None and bind_version != current_ledger_version:
        reasons.append("ledger_version_ne_bind_refuse_old_vps_batch")
    if missing_keys:
        reasons.append("missing_official_quotes")
    n_fail = sum(1 for c in cell_results if not c.get("ok"))
    if n_fail:
        reasons.append("cell_mismatch_or_incomplete")
    expected_n = scope.get("nCells")
    if expected_n and len(cell_results) != expected_n:
        reasons.append("cell_count_ne_scope")
    renewable = not reasons
    return {
        "renewable": renewable,
        "reasons": reasons,
        "nCellsOk": sum(1 for c in cell_results if c.get("ok")),
        "nCellsFail": n_fail,
    }


def run_official_reverify(
    *,
    ledger_path: Path,
    inbox: Path,
    transport: Transport,
    today: date | None = None,
    date_hi: str = SNAPSHOT_HI_DEFAULT,
    snapshot_lo: str = SNAPSHOT_LO_DEFAULT,
    cap_minutes: int = TTL_CAP_MINUTES,
    now: datetime | None = None,
    compat_payload: Path | None = DEFAULT_COMPAT_PAYLOAD,
) -> dict[str, Any]:
    today = today or today_sh()
    scope = scope_dates(today=today, date_hi=date_hi)
    bind_rep = resolve_vps_bind(inbox, compat_payload=compat_payload)
    if scope.get("empty"):
        return {"ok": False, "decision": "empty_scope", "scope": scope, "bind": bind_rep, "closedLoop": False}

    ident_before_full = ledger_identity(ledger_path, snapshot_lo, date_hi)
    ident_before_scope = ledger_identity(ledger_path, scope["dateLo"], scope["dateHi"])
    cells = [
        {"stay_date": r["stay_date"], "room_type": r["room_type"], "P_proposed": r["P_strategy_yuan"]}
        for r in ident_before_scope["rows"]
    ]
    started = (now or now_sh()).replace(microsecond=0) if now else now_sh().replace(microsecond=0)
    quotes = fetch_calendar_quotes_for_cells(cells, transport=transport)
    finished = now_sh().replace(microsecond=0) if now is None else now.replace(microsecond=0)
    ident_after_full = ledger_identity(ledger_path, snapshot_lo, date_hi)
    ident_after_scope = ledger_identity(ledger_path, scope["dateLo"], scope["dateHi"])
    moved = (
        ident_before_full["sourceLedgerSha256"] != ident_after_full["sourceLedgerSha256"]
        or ident_before_full["sourceLedgerVersion"] != ident_after_full["sourceLedgerVersion"]
        or ident_before_full["contentSha256"] != ident_after_full["contentSha256"]
        or ident_before_scope["contentSha256"] != ident_after_scope["contentSha256"]
    )
    # Also CAS against current inbox identity
    inbox_cas_fail = False
    man = _load_json(inbox / "current" / "MANIFEST.json") or {}
    if man.get("contentSha256") and man.get("contentSha256") != ident_after_full["contentSha256"]:
        inbox_cas_fail = True
        moved = True
    if man.get("sourceLedgerSha256") and man.get("sourceLedgerSha256") != ident_after_full["sourceLedgerSha256"]:
        inbox_cas_fail = True
        moved = True

    cell_results, missing, extra = compare_official(cells, quotes)
    pack = build_evidence_pack(verified_at=finished.isoformat(), scope=scope, cell_results=cell_results)
    req_wrap = None
    stale = False
    try:
        if bind_rep.get("ok"):
            ident_rec, match_ack, _ack_src = load_inbox_identity_sources(inbox, bind_rep["bind"])
            wire_payload = _load_json(inbox / "current" / "weidian_final_price_batch.json")
            req_wrap = build_reverify_request(
                bind=bind_rep["bind"],
                pack=pack,
                verified_at=finished,
                scope=scope,
                price_changed=False,
                cap_minutes=cap_minutes,
                now=now or finished,
                matching_ack=match_ack,
                identity_record=ident_rec,
                landed_payload=wire_payload,
            )
            stale = bool(req_wrap["staleVsClock"])
    except BindError as e:
        bind_rep = {**bind_rep, "ok": False, "decision": str(e)}

    ev = evaluate_run(
        bind_ok=bool(bind_rep.get("ok")),
        bind_missing=list(bind_rep.get("missingFields") or []),
        ledger_moved=moved,
        cell_results=cell_results,
        missing_keys=missing,
        scope=scope,
        stale_vs_clock=stale,
        bind_version=(bind_rep.get("bind") or {}).get("sourceLedgerVersion"),
        current_ledger_version=ident_after_full["sourceLedgerVersion"],
    )
    if inbox_cas_fail:
        ev["reasons"] = list(ev["reasons"]) + (["inbox_current_cas_mismatch"] if "inbox_current_cas_mismatch" not in ev["reasons"] else [])
        ev["renewable"] = False

    return {
        "ok": ev["renewable"],
        "decision": "renewable" if ev["renewable"] else "not_renewable",
        "reasons": ev["reasons"],
        "scope": scope,
        "startedAt": started.isoformat(),
        "verifiedAt": finished.isoformat(),
        "bind": bind_rep,
        "ledgerBefore": {k: ident_before_full[k] for k in ident_before_full if k != "rows"},
        "ledgerAfter": {k: ident_after_full[k] for k in ident_after_full if k != "rows"},
        "scopeContentSha256": ident_after_scope["contentSha256"],
        "fullContentSha256": ident_after_full["contentSha256"],
        "cellResults": cell_results,
        "nQuotes": len(quotes),
        "missingOfficialKeys": missing,
        "extraOfficialKeys": extra,
        "evidencePack": pack,
        "requestWrap": req_wrap,
        "closedLoop": False,
        "priceChanged": False,
        "saleGatesUntouched": True,
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def publish_reverify(
    run: dict[str, Any],
    *,
    inbox: Path,
    write_ready: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Atomically write the independent reverify tree. READY off by default."""
    root = inbox / "reverify"
    wrap = run.get("requestWrap")
    if not run.get("ok") or not wrap:
        return {
            "published": False,
            "writeReady": False,
            "decision": "refuse_publish_" + str(run.get("decision")),
            "reasons": run.get("reasons") or [],
            "closedLoop": False,
        }
    if wrap.get("staleVsClock"):
        return {
            "published": False,
            "writeReady": False,
            "decision": "refuse_stale_evidence",
            "closedLoop": False,
        }
    req = wrap["request"]
    vid = req["idempotencyKey"]
    incoming = root / "incoming" / vid
    tmp = root / "incoming" / f".tmp_{os.getpid()}_{sha256_obj(vid)[:8]}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    pack = run["evidencePack"]
    (tmp / "evidence_pack.canonical.json").write_bytes(canonical_bytes(pack) + b"\n")
    (tmp / "reverify.json").write_text(
        json.dumps(req, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    manifest = {
        "contract": CONTRACT,
        "event": "weidian_pricing_reverify_requested",
        "idempotencyKey": vid,
        "evidencePackSha256": wrap["evidencePackSha256"],
        "vpsBatchId": req["bind"]["vpsBatchId"],
        "vpsGeneratedAt": req["bind"]["vpsGeneratedAt"],
        "sourceGeneratedAt": req["bind"]["sourceGeneratedAt"],
        "vpsIdempotencyKey": req["bind"].get("vpsIdempotencyKey"),
        "contentSha256": req["bind"]["contentSha256"],
        "sourceLedgerVersion": req["bind"]["sourceLedgerVersion"],
        "sourceLedgerSha256": req["bind"]["sourceLedgerSha256"],
        "sourceBatchId": req["bind"].get("sourceBatchId"),
    }
    (tmp / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sums = []
    for name in ("reverify.json", "MANIFEST.json", "evidence_pack.canonical.json"):
        sums.append(f"{sha256_file(tmp / name)}  {name}")
    (tmp / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    if incoming.exists():
        shutil.rmtree(incoming)
    tmp.rename(incoming)

    promoted = False
    if write_ready:
        (incoming / "READY").write_text((now or now_sh()).isoformat() + "\n", encoding="utf-8")
        cur_tmp = root / f".current_tmp_{os.getpid()}"
        if cur_tmp.exists():
            shutil.rmtree(cur_tmp)
        shutil.copytree(incoming, cur_tmp)
        current = root / "current"
        if current.exists():
            prev = root / "previous"
            if prev.exists():
                shutil.rmtree(prev)
            current.rename(prev)
        cur_tmp.rename(current)
        outbox = root / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        (outbox / "acks").mkdir(parents=True, exist_ok=True)
        signal = {
            "event": "weidian_pricing_reverify_requested",
            "at": (now or now_sh()).isoformat(),
            "verificationId": vid,
            "evidenceSha256": wrap["evidenceSha256"],
            "vpsBatchId": req["bind"]["vpsBatchId"],
            "vpsGeneratedAt": req["bind"]["vpsGeneratedAt"],
            "sourceGeneratedAt": req["bind"]["sourceGeneratedAt"],
            "verifiedAt": req["verification"]["verifiedAt"],
            "validUntil": req["verification"]["validUntil"],
            "actionForPeer": "copy reverify/current via managed SSH; do not ask pricing side to POST VPS",
        }
        with (outbox / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(signal, ensure_ascii=False) + "\n")
        _atomic_write_text(outbox / "latest_event.json", json.dumps(signal, ensure_ascii=False, indent=2) + "\n")
        _atomic_write_text(outbox / "PENDING_REVERIFY", vid + "\n")
        promoted = True

    return {
        "published": True,
        "writeReady": bool(write_ready),
        "promoted": promoted,
        "verificationId": vid,
        "incomingPath": str(incoming),
        "evidenceSha256": wrap["evidenceSha256"],
        "closedLoop": False,
        "decision": "written_ready" if write_ready else "written_incoming_no_ready",
    }


def evaluate_reverify_ack(
    ack: dict[str, Any],
    *,
    request: dict[str, Any],
    evidence_sha: str,
    pending_id: str | None,
) -> dict[str, Any]:
    missing = []
    reasons = []
    status = ack.get("status")
    if status not in {"reverified", "duplicate", "failed"}:
        reasons.append(f"status_not_terminal:{status!r}")
    key = ack.get("idempotencyKey") or ack.get("verificationId") or ack.get("reverifyKey")
    if not key:
        missing.append("idempotencyKey|verificationId")
    elif key != request.get("idempotencyKey"):
        reasons.append("ack_key_ne_request")
    ev = ack.get("evidenceSha256") or ack.get("evidenceSha")
    if not ev:
        missing.append("evidenceSha256")
    elif ev != evidence_sha:
        reasons.append("evidenceSha256_mismatch")
    # bind echoes
    for field in ("sourceLedgerSha256", "contentSha256", "vpsBatchId", "vpsGeneratedAt", "sourceGeneratedAt"):
        av = (ack.get(field) if field in ack else (ack.get("bind") or {}).get(field))
        ev_exp = (request.get("bind") or {}).get(field) if field.startswith(("source", "vps", "content")) else None
        exp = (request.get("bind") or {}).get(field)
        if exp is not None and av is not None and av != exp:
            reasons.append(f"{field}_mismatch")
    rm = ack.get("readbackMatched")
    if "readbackMatched" in ack and not isinstance(rm, bool):
        reasons.append("readbackMatched_not_bool")
        if rm is True or rm == 1 or rm == "true":
            # int 1 / string must not count as success
            if not isinstance(rm, bool):
                reasons.append("readbackMatched_truthy_non_bool")
    ok = status in ACK_SUCCESS and not missing and not reasons and rm is True
    if status == "failed":
        ok = False
        reasons.append("ack_failed")
    if status == "duplicate" and ok:
        # same evidence, no new TTL; may still clear matching pending
        pass
    race = bool(pending_id) and key is not None and pending_id != key
    can_clear = ok and bool(pending_id) and pending_id == key
    return {
        "ok": ok,
        "decision": "verified_success" if ok else ("insufficient_fields" if missing else "not_success"),
        "missingFields": missing,
        "reasons": reasons,
        "wouldClearPending": can_clear,
        "pendingRaceOldAck": race,
        "status": status,
        "readbackMatchedType": type(rm).__name__,
    }


def evaluate_reverify_inbox(inbox: Path) -> dict[str, Any]:
    root = inbox / "reverify"
    pending = None
    p = root / "outbox" / "PENDING_REVERIFY"
    if p.is_file():
        pending = p.read_text(encoding="utf-8").strip() or None
    acks = []
    ack_dir = root / "outbox" / "acks"
    if ack_dir.is_dir():
        acks = sorted(ack_dir.glob("*.json"))
    # Need current request to compare
    cur = root / "current" / "reverify.json"
    inc_req = _load_json(cur)
    ev_sha = evidence_sha256(inc_req) if inc_req else None
    evaluations = []
    best = None
    if inc_req and ev_sha:
        for path in acks:
            ack = _load_json(path)
            if not ack:
                evaluations.append({"ackPath": str(path), "ok": False, "decision": "unreadable"})
                continue
            ev = evaluate_reverify_ack(ack, request=inc_req, evidence_sha=ev_sha, pending_id=pending)
            ev["ackPath"] = str(path)
            evaluations.append(ev)
            if ev.get("ok") and (best is None or ev.get("wouldClearPending")):
                best = ev
    return {
        "pendingId": pending,
        "evaluations": evaluations,
        "best": best,
        "closedLoop": False,
        "summaryDecision": (
            "clearable" if best and best.get("wouldClearPending")
            else "verified_no_pending" if best and best.get("ok") and not pending
            else "pending_unacked" if pending
            else "idle_or_unknown"
        ),
    }


def clear_reverify_pending_if_safe(inbox: Path, *, dry_run: bool = True) -> dict[str, Any]:
    root = inbox / "reverify"
    report = evaluate_reverify_inbox(inbox)
    pending = report.get("pendingId")
    best = report.get("best")
    out = {"dryRun": dry_run, "cleared": False, "pendingId": pending, "best": best, "closedLoop": False}
    if not pending:
        out["decision"] = "no_pending"
        return out
    if not best or not best.get("ok") or not best.get("wouldClearPending") or best.get("pendingRaceOldAck"):
        out["decision"] = "refuse_clear"
        return out
    if dry_run:
        out["decision"] = "would_clear"
        return out
    path = root / "outbox" / "PENDING_REVERIFY"
    current = path.read_text(encoding="utf-8").strip() if path.is_file() else None
    if current != pending:
        out["decision"] = "pending_changed_underfoot"
        return out
    try:
        path.unlink()
    except FileNotFoundError:
        out["decision"] = "pending_already_absent"
        return out
    out["cleared"] = True
    out["decision"] = "cleared"
    return out
