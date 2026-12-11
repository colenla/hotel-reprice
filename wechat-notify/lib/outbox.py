"""Durable outbox / failure / sent receipts (never store to_wxid)."""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .secrets import redact_obj

ROOT = Path(__file__).resolve().parents[1]
OUTBOX = ROOT / "outbox"
FAILURES = ROOT / "failures"
SENT = ROOT / "sent"
SH = timezone(timedelta(hours=8))


def _now() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def _atomic_write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    data = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(data, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def enqueue(payload: dict[str, Any]) -> dict[str, Any]:
    """Write a pending notify record. Returns public record (no secrets)."""
    OUTBOX.mkdir(parents=True, exist_ok=True)
    nid = payload.get("notify_id") or uuid.uuid4().hex
    rec = {
        "notify_id": nid,
        "at": _now(),
        "status": "pending",
        "kind": payload.get("kind"),
        "content": payload.get("content"),
        "meta": redact_obj(payload.get("meta") or {}),
        "machine": payload.get("machine"),
        "attempts": 0,
    }
    path = OUTBOX / f"{nid}.json"
    _atomic_write(path, rec)
    return rec


def mark_sent(notify_id: str, detail: dict[str, Any] | None = None) -> Path:
    src = OUTBOX / f"{notify_id}.json"
    rec = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {"notify_id": notify_id}
    rec["status"] = "sent"
    rec["sent_at"] = _now()
    rec["detail"] = redact_obj(detail or {})
    # drop content duplication in sent index is fine to keep for audit of text only
    dest = SENT / f"{notify_id}.json"
    _atomic_write(dest, rec)
    if src.exists():
        src.unlink()
    return dest


def mark_failure(notify_id: str | None, reason: str, payload: dict[str, Any] | None = None) -> Path:
    FAILURES.mkdir(parents=True, exist_ok=True)
    nid = notify_id or uuid.uuid4().hex
    rec = {
        "notify_id": nid,
        "at": _now(),
        "status": "failed",
        "reason": str(reason)[:500],
        "payload": redact_obj(payload or {}),
    }
    # also bump outbox attempt if present
    src = OUTBOX / f"{nid}.json"
    if src.exists():
        try:
            cur = json.loads(src.read_text(encoding="utf-8"))
            cur["attempts"] = int(cur.get("attempts") or 0) + 1
            cur["last_error"] = rec["reason"]
            cur["last_attempt_at"] = _now()
            _atomic_write(src, cur)
        except Exception:
            pass
    dest = FAILURES / f"{int(time.time())}_{nid}.json"
    _atomic_write(dest, rec)
    return dest


def list_pending(limit: int = 50) -> list[dict[str, Any]]:
    if not OUTBOX.exists():
        return []
    items = sorted(OUTBOX.glob("*.json"), key=lambda p: p.stat().st_mtime)
    out = []
    for p in items[-limit:]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def latest_failures(limit: int = 20) -> list[dict[str, Any]]:
    if not FAILURES.exists():
        return []
    items = sorted(FAILURES.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in items[:limit]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out
