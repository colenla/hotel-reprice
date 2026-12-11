"""Atomic local publish of weidian final prices from strategy ledger.

Shared-box inbox for 酒店微店 transport (they SSH). This side NEVER pushes VPS.
Content identity = ledger version + contentSha256 of priceFen cells.
Transport TTL (generatedAt/staleAfter) is separate metadata and MUST NOT alone
make an unchanged frozen/strategy package appear as a new price source.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .runtime_paths import reprice_state, weidian_publish_enabled

SH = timezone(timedelta(hours=8))

def _load_room_types() -> list[tuple[int, str]]:
    """Ministore/weidian room-type id map. Never ship production ids in this tree."""
    from .constants import REPO_ROOT

    path = Path(
        os.environ.get(
            "HOSTEX_MINISTORE_ROOM_MAP",
            str(REPO_ROOT / "config" / "ministore_room_map.example.json"),
        )
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: list[tuple[int, str]] = []
    for item in raw:
        if isinstance(item, dict):
            out.append((int(item["room_type_id"]), str(item["room_type"])))
        else:
            out.append((int(item[0]), str(item[1])))
    if not out:
        raise ValueError("empty ministore room map")
    return out


ROOM_TYPES = _load_room_types()

# Inbox + date window: env / example defaults only (no production store ids or paths).
DEFAULT_INBOX_ROOT = Path(
    os.environ.get(
        "HOSTEX_WEIDIAN_INBOX",
        str(Path(__file__).resolve().parents[2] / "var" / "ministore-inbox"),
    )
)
DATE_LO_DEFAULT = os.environ.get("HOSTEX_MINISTORE_DATE_LO", "2026-11-20")
DATE_HI_DEFAULT = os.environ.get("HOSTEX_MINISTORE_DATE_HI", "2026-12-31")
# Complete-pack gate defaults (override with env). Do not point at a live store window.
PRODUCTION_INBOX_ROOT = DEFAULT_INBOX_ROOT
PRODUCTION_DATE_LO = os.environ.get("HOSTEX_WEIDIAN_PACK_DATE_LO", DATE_LO_DEFAULT)
PRODUCTION_DATE_HI = os.environ.get("HOSTEX_WEIDIAN_PACK_DATE_HI", DATE_HI_DEFAULT)
PRODUCTION_NCELLS = int(os.environ.get("HOSTEX_WEIDIAN_PACK_NCELLS", "336"))
PRODUCTION_DECEMBER_START = os.environ.get("HOSTEX_WEIDIAN_DECEMBER_START", "2026-12-01")
# Placeholder verified-batch identity for tests; replace in your own ops notes, never commit live fingerprints.
VERIFIED_V41_BATCH_ID = os.environ.get("HOSTEX_WEIDIAN_VERIFIED_BATCH_ID", "strategy-EXAMPLE-BATCH-ID")
VERIFIED_V41_CONTENT_SHA256 = os.environ.get(
    "HOSTEX_WEIDIAN_VERIFIED_CONTENT_SHA256",
    "EXAMPLE_CONTENT_SHA256_PLACEHOLDER_000000000000000000000000000000",
)



def _now() -> datetime:
    return datetime.now(SH)


def _half_fen(p: int) -> int:
    return int(round(float(p) / 2)) * 100


def inbox_root() -> Path:
    v = os.environ.get("HOSTEX_WEIDIAN_INBOX")
    return Path(v) if v else DEFAULT_INBOX_ROOT


def is_production_inbox(root: Path | None = None) -> bool:
    """True when the resolved inbox is the live shared-box path (not a test inbox)."""
    target = (root if root is not None else inbox_root()).resolve()
    return target == Path(PRODUCTION_INBOX_ROOT).resolve()


def no_december_flag(date_hi: str) -> bool:
    """True iff date_hi is strictly before 2026-12-01 (December not included)."""
    return datetime.fromisoformat(date_hi).date() < datetime.fromisoformat(PRODUCTION_DECEMBER_START).date()


def pack_has_january(rows: list[dict]) -> bool:
    return any(str(r.get("stay_date") or "") >= "2027-01-01" for r in rows)


def fen_rule_holds(rows: list[dict]) -> bool:
    for r in rows:
        p = r.get("P_strategy_yuan")
        if p is None:
            return False
        if int(r.get("priceFen") or -1) != _half_fen(int(p)):
            return False
    return True


def production_pack_gate_reasons(date_lo: str, date_hi: str, rows: list[dict]) -> list[str]:
    """Reasons a pack must not be written to the production inbox. Empty = ok."""
    reasons: list[str] = []
    if date_lo != PRODUCTION_DATE_LO:
        reasons.append(f"date_lo_not_{PRODUCTION_DATE_LO}")
    if date_hi != PRODUCTION_DATE_HI:
        reasons.append(f"date_hi_not_{PRODUCTION_DATE_HI}")
    if len(rows) != PRODUCTION_NCELLS:
        reasons.append(f"nCells_{len(rows)}_not_{PRODUCTION_NCELLS}")
    if pack_has_january(rows):
        reasons.append("has_january_or_2027")
    if not fen_rule_holds(rows):
        reasons.append("fen_rule_mismatch")
    return reasons


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def build_rows_from_ledger(
    ledger: dict,
    *,
    date_lo: str,
    date_hi: str,
) -> list[dict]:
    cells = ledger.get("cells") or {}
    rows = []
    d0 = datetime.fromisoformat(date_lo).date()
    d1 = datetime.fromisoformat(date_hi).date()
    d = d0
    while d <= d1:
        ds = d.isoformat()
        for rid, rname in ROOM_TYPES:
            key = f"{ds}|{rname}"
            c = cells.get(key)
            if not c or c.get("P_strategy") is None:
                raise RuntimeError(f"missing ledger cell {key}")
            P = int(c["P_strategy"])
            half = int(round(P / 2))
            rows.append({
                "stay_date": ds,
                "room_type": rname,
                "roomTypeId": rid,
                "P_strategy_yuan": P,
                "half_yuan": half,
                "priceFen": half * 100,
            })
        d += timedelta(days=1)
    return rows


def content_sha256(rows: list[dict]) -> str:
    canon = json.dumps(
        [{"roomTypeId": r["roomTypeId"], "date": r["stay_date"], "priceFen": r["priceFen"]} for r in rows],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canon.encode()).hexdigest()


def publish_weidian_final_from_ledger(
    ledger_path: Path,
    *,
    inbox: Path | None = None,
    date_lo: str = DATE_LO_DEFAULT,
    date_hi: str = DATE_HI_DEFAULT,
    trigger: str = "manual",
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Export contract JSON + manifest to shared inbox; READY only when content changed (or force).

    Returns result including published/deduped, paths, and signal payload.
    dry_run=True evaluates gate + dedup and returns without writing READY/current/PENDING.
    """
    if not weidian_publish_enabled():
        return {
            "published": False,
            "deduped": False,
            "skipped": True,
            "reason": "weidian_paused",
            "trigger": trigger,
        }
    root = inbox or inbox_root()
    incoming = root / "incoming"
    current = root / "current"
    outbox = root / "outbox"
    state_dir = reprice_state() / "weidian_publish"
    state_dir.mkdir(parents=True, exist_ok=True)
    last_path = state_dir / "last_published.json"

    ledger_bytes = ledger_path.read_bytes()
    ledger_sha = hashlib.sha256(ledger_bytes).hexdigest()
    ledger = json.loads(ledger_bytes.decode("utf-8"))
    rows = build_rows_from_ledger(ledger, date_lo=date_lo, date_hi=date_hi)
    csha = content_sha256(rows)
    ledger_ver = ledger.get("version")

    if is_production_inbox(root):
        gate_reasons = production_pack_gate_reasons(date_lo, date_hi, rows)
        if gate_reasons:
            return {
                "published": False,
                "deduped": False,
                "skipped": True,
                "dryRun": dry_run,
                "error": "production_inbox_gate",
                "reason": "production_inbox_incomplete_or_invalid_pack",
                "gateReasons": gate_reasons,
                "dateRange": [date_lo, date_hi],
                "nCells": len(rows),
                "hasJanuary": pack_has_january(rows),
                "contentSha256": csha,
                "sourceLedgerVersion": ledger_ver,
                "sourceLedgerSha256": ledger_sha,
                "trigger": trigger,
                "note": "Refused to write READY/current/PENDING_DELIVERY for a non-complete production pack.",
            }

    last = {}
    if last_path.is_file():
        try:
            last = json.loads(last_path.read_text(encoding="utf-8"))
        except Exception:
            last = {}

    now = _now().replace(microsecond=0)
    generated_at = now.isoformat()
    stale_after = (now + timedelta(minutes=60)).isoformat()

    # Dedup: same source content → no new READY (TTL rewrite alone is NOT a new source)
    if (
        not force
        and last.get("contentSha256") == csha
        and last.get("sourceLedgerVersion") == ledger_ver
        and last.get("sourceLedgerSha256") == ledger_sha
    ):
        return {
            "published": False,
            "deduped": True,
            "dryRun": dry_run,
            "reason": "content_and_ledger_unchanged",
            "contentSha256": csha,
            "sourceLedgerVersion": ledger_ver,
            "sourceLedgerSha256": ledger_sha,
            "dateRange": [date_lo, date_hi],
            "nCells": len(rows),
            "currentPath": str(current),
            "note": "Transport TTL was NOT bumped. Unchanged strategy must not look like a new batch.",
        }

    batch_id = f"strategy-v{ledger_ver}-{csha[:12]}-{now.strftime('%Y%m%d%H%M%S')}"
    room_payload = []
    for rid, _rname in ROOM_TYPES:
        nights = [{"date": r["stay_date"], "priceFen": r["priceFen"]} for r in rows if r["roomTypeId"] == rid]
        room_payload.append({"roomTypeId": rid, "nights": nights})

    wire = {
        "contract": "keyi.weidian-final-price.v1",
        "idempotencyKey": f"ledger-v{ledger_ver}-{csha[:16]}",
        "generatedAt": generated_at,
        "staleAfter": stale_after,
        "currency": "CNY",
        "roomTypes": room_payload,
    }
    assert set(wire.keys()) == {
        "contract", "idempotencyKey", "generatedAt", "staleAfter", "currency", "roomTypes",
    }

    manifest = {
        "contract": "keyi.weidian-final-price.v1",
        "batchId": batch_id,
        "dateRange": [date_lo, date_hi],
        "nRoomTypes": 8,
        "nNights": (datetime.fromisoformat(date_hi).date() - datetime.fromisoformat(date_lo).date()).days + 1,
        "nCells": len(rows),
        "roomTypeIds": [i for i, _ in ROOM_TYPES],
        "priceRule": "priceFen = round(P_strategy / 2) * 100; halved once by pricing side; VPS must not re-halve",
        "currency": "CNY",
        "producedAt": generated_at,
        "transportTtlMinutes": 60,
        "staleAfterHint": stale_after,
        "sourceLedgerVersion": ledger_ver,
        "sourceLedgerSha256": ledger_sha,
        "contentSha256": csha,
        "ledgerUpdatedAt": ledger.get("updated_at"),
        "trigger": trigger,
        "noDecember": no_december_flag(date_hi),
        "noMonthlyBaseOverride": True,
        "P_is": "strategy_ledger.P_strategy",
        "dedupRule": "Skip READY if contentSha256+ledger version+ledger sha unchanged; never publish by TTL-only rewrite",
        "receiverOwns": ["managed SSH copy to VPS incoming", "unique writer", "live push", f"{len(rows)}-cell readback"],
        "pricingSideMustNot": ["direct VPS push", "chat tokens", "second public credential port"],
    }

    if dry_run:
        return {
            "published": False,
            "deduped": False,
            "wouldPublish": True,
            "dryRun": True,
            "reason": "dry_run_no_write",
            "batchId": batch_id,
            "contentSha256": csha,
            "sourceLedgerVersion": ledger_ver,
            "sourceLedgerSha256": ledger_sha,
            "dateRange": [date_lo, date_hi],
            "nCells": len(rows),
            "noDecember": no_december_flag(date_hi),
            "currentPath": str(current),
            "note": "dry_run: READY/current/PENDING_DELIVERY were not written.",
        }

    batch_dir = incoming / batch_id
    tmp = incoming / f".tmp_{batch_id}_{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)

    (tmp / "weidian_final_price_batch.json").write_text(
        json.dumps(wire, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (tmp / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    # P vs fen对照 for human/agent audit (not required by HTTP contract)
    lines = ["stay_date,roomTypeId,room_type,P_strategy_yuan,priceFen"]
    for r in rows:
        lines.append(
            f"{r['stay_date']},{r['roomTypeId']},{r['room_type']},{r['P_strategy_yuan']},{r['priceFen']}"
        )
    (tmp / "P_strategy_vs_priceFen.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    sums = []
    for name in ("weidian_final_price_batch.json", "MANIFEST.json", "P_strategy_vs_priceFen.csv"):
        p = tmp / name
        sums.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {name}")
    (tmp / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    # Finalize batch dir then READY
    if batch_dir.exists():
        shutil.rmtree(batch_dir)
    tmp.rename(batch_dir)
    (batch_dir / "READY").write_text(generated_at + "\n", encoding="utf-8")

    # Atomic current pointer: replace directory
    root.mkdir(parents=True, exist_ok=True)
    cur_tmp = root / f".current_tmp_{os.getpid()}"
    if cur_tmp.exists():
        shutil.rmtree(cur_tmp)
    shutil.copytree(batch_dir, cur_tmp)
    if current.exists():
        prev = root / "previous"
        if prev.exists():
            shutil.rmtree(prev)
        current.rename(prev)
    cur_tmp.rename(current)

    signal = {
        "event": "weidian_pricing_source_updated",
        "at": generated_at,
        "batchId": batch_id,
        "currentPath": str(current.resolve()),
        "batchPath": str(batch_dir.resolve()),
        "contentSha256": csha,
        "sourceLedgerVersion": ledger_ver,
        "sourceLedgerSha256": ledger_sha,
        "nCells": len(rows),
        "dateRange": [date_lo, date_hi],
        "trigger": trigger,
        "actionForPeer": "copy current/ via managed SSH to VPS restricted incoming; unique writer push; do not ask pricing side to POST",
        "transportTtlSeparateFromSource": True,
    }

    outbox.mkdir(parents=True, exist_ok=True)
    # Durable outbox for parent routine (append-only jsonl + latest)
    with (outbox / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(signal, ensure_ascii=False) + "\n")
    _atomic_write(outbox / "latest_event.json", json.dumps(signal, ensure_ascii=False, indent=2) + "\n")
    # Also a PENDING_DELIVERY flag until peer clears (optional; peer may ignore)
    _atomic_write(outbox / "PENDING_DELIVERY", batch_id + "\n")

    pub_state = {
        "batchId": batch_id,
        "contentSha256": csha,
        "sourceLedgerVersion": ledger_ver,
        "sourceLedgerSha256": ledger_sha,
        "publishedAt": generated_at,
        "currentPath": str(current),
        "trigger": trigger,
    }
    _atomic_write(last_path, json.dumps(pub_state, ensure_ascii=False, indent=2) + "\n")

    return {
        "published": True,
        "deduped": False,
        **pub_state,
        "signal": signal,
        "wireIdempotencyKey": wire["idempotencyKey"],
        "generatedAt": generated_at,
        "staleAfter": stale_after,
    }


# Back-compat alias used by earlier draft
def export_weidian_final_from_ledger(ledger_path: Path, **kwargs) -> dict[str, Any]:
    return publish_weidian_final_from_ledger(ledger_path, **kwargs)
