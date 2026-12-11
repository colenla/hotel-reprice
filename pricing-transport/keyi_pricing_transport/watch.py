from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from .model import SUCCESS_STATUSES

Apply = Callable[[Path], dict]


def watch_once(inbox: Path, stage_dir: Path, apply: Apply) -> dict:
    """One pass. The inbox directory itself is not treated as a VPS source."""
    pending_path = inbox / "outbox" / "PENDING_DELIVERY"
    if not pending_path.is_file():
        return {"status": "idle", "pendingCleared": False}
    pending = pending_path.read_text(encoding="utf-8").strip()
    current = inbox / "current"
    staged = stage_dir / pending
    if staged.exists():
        for child in staged.iterdir():
            if child.is_file():
                child.unlink()
    else:
        staged.mkdir(parents=True)
    for name in ("weidian_final_price_batch.json", "MANIFEST.json", "READY", "SHA256SUMS.txt"):
        source = current / name
        if source.is_file():
            (staged / name).write_bytes(source.read_bytes())
    event = inbox / "outbox" / "latest_event.json"
    if event.is_file():
        (staged / "latest_event.json").write_bytes(event.read_bytes())
    ack = apply(staged)
    ack_dir = inbox / "outbox" / "acks"
    ack_dir.mkdir(parents=True, exist_ok=True)
    name = ack.get("sourceBatchId") or pending
    target = ack_dir / f"{name}.json"
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(ack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(target)
    with (inbox / "outbox" / "acks.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(ack, ensure_ascii=False) + "\n")
    still = pending_path.read_text(encoding="utf-8").strip() if pending_path.is_file() else ""
    if ack.get("status") in SUCCESS_STATUSES and ack.get("readbackMatched") is True and ack.get("pendingCleared") is True and still == pending:
        pending_path.unlink()
        ack["pendingCleared"] = True
    else:
        ack["pendingCleared"] = False
    return ack
