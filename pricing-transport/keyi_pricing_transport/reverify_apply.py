from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Callable

from .apply import Poster, exclusive_lock
from .errors import TransportError
from .model import REVERIFY_CONTRACT, REVERIFY_EVENT

Clock = Callable[[], datetime]
PACKAGE_FILES = ("reverify.json", "MANIFEST.json", "READY", "evidence_pack.canonical.json")
SUCCESS = frozenset({"reverified", "duplicate"})


def apply_reverify_once(current: Path, poster: Poster, clock: Clock, lock_path: Path, outbox: Path) -> dict:
    outbox.mkdir(parents=True, exist_ok=True)
    try:
        with exclusive_lock(lock_path):
            return _locked(current, poster, clock, outbox)
    except TransportError as exc:
        ack = _failed(None, exc.code, str(exc))
        _write(outbox / "attempts" / "last-error.json", ack)
        return ack


def watch_reverify_once(inbox: Path, stage_dir: Path, apply: Callable[[Path], dict]) -> dict:
    """Copy one stable current/ and clear PENDING_REVERIFY only if that same id is still pending."""
    pending_path = inbox / "outbox" / "PENDING_REVERIFY"
    if not pending_path.is_file():
        return {"status": "idle", "pendingCleared": False, "readbackMatched": False}
    pending = pending_path.read_text(encoding="utf-8").strip()
    current = inbox / "current"
    staged = stage_dir / pending.replace("/", "_")
    if staged.exists():
        for child in staged.iterdir():
            if child.is_file():
                child.unlink()
    else:
        staged.mkdir(parents=True)
    for name in PACKAGE_FILES:
        source = current / name
        if source.is_file():
            (staged / name).write_bytes(source.read_bytes())
    ack = apply(staged)
    ack_dir = inbox / "outbox" / "acks"
    ack_dir.mkdir(parents=True, exist_ok=True)
    target = ack_dir / f"{pending}.json"
    _write(target, ack)
    with (inbox / "outbox" / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(ack, ensure_ascii=False) + "\n")
    still = pending_path.read_text(encoding="utf-8").strip() if pending_path.is_file() else ""
    clear = ack.get("status") in SUCCESS and ack.get("readbackMatched") is True and still == pending
    if clear:
        pending_path.unlink()
    ack["pendingCleared"] = clear
    _write(target, ack)
    return ack


def _locked(current: Path, poster: Poster, clock: Clock, outbox: Path) -> dict:
    try:
        raw, manifest = _load(current)
    except TransportError as exc:
        ack = _failed(None, exc.code, str(exc))
        _write(outbox / "attempts" / "last-error.json", ack)
        return ack
    try:
        response = poster(raw)
    except TransportError as exc:
        return _failed(manifest, exc.code, str(exc))
    if response.get("readbackMatched") is not True:
        return _failed(manifest, "READBACK_MISMATCH", "复核响应的 readbackMatched 不是布尔 true。没有续期。")
    status = response.get("status")
    updated = response.get("staleAfterUpdated")
    if status == "duplicate":
        ack = _ack(manifest, "duplicate", response, clock)
    elif status == "reverified" and isinstance(updated, int) and not isinstance(updated, bool) and updated > 0:
        ack = _ack(manifest, "reverified", response, clock)
    else:
        return _failed(manifest, "REVERIFY_RESPONSE", "复核响应的 status 不是 reverified 或 duplicate。没有改 generatedAt。")
    _write(outbox / "acks" / f"{manifest['idempotencyKey']}.json", ack)
    return ack


def _load(current: Path) -> tuple[bytes, dict]:
    if not (current / "READY").is_file():
        raise TransportError("NO_READY", "reverify/current 没有 READY。没有 POST。")
    manifest_path = current / "MANIFEST.json"
    request_path = current / "reverify.json"
    pack_path = current / "evidence_pack.canonical.json"
    if not manifest_path.is_file() or not request_path.is_file() or not pack_path.is_file():
        raise TransportError("PAYLOAD", "复核目录必须有 reverify.json、MANIFEST.json 和 evidence_pack.canonical.json。")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("contract") != REVERIFY_CONTRACT or manifest.get("event") != REVERIFY_EVENT:
        raise TransportError("PAYLOAD", "事件必须是 weidian_pricing_reverify_requested。没有把它当成改价。")
    raw = request_path.read_bytes()
    body = json.loads(raw.decode("utf-8"))
    pack_bytes = pack_path.read_bytes().strip()
    pack_sha = hashlib.sha256(pack_bytes).hexdigest()
    verification = body.get("verification") if isinstance(body.get("verification"), dict) else {}
    if body.get("contract") != REVERIFY_CONTRACT:
        raise TransportError("PAYLOAD", "reverify.json 的 contract 不正确。没有 POST 到改价接口。")
    if manifest.get("idempotencyKey") != body.get("idempotencyKey"):
        raise TransportError("PAYLOAD", "清单和 reverify.json 的幂等键不一致。没有 POST。")
    if verification.get("evidencePackSha256") != pack_sha or manifest.get("evidencePackSha256") != pack_sha:
        raise TransportError("HASH_MISMATCH", "随包 evidence_pack 的 sha256 与 verification.evidencePackSha256 不一致。没有 POST。")
    embedded = body.get("evidencePack")
    if hashlib.sha256(_canonical(embedded).encode("utf-8")).hexdigest() != pack_sha:
        raise TransportError("HASH_MISMATCH", "reverify.json 里的 evidencePack 与随包文件不是同一份规范化证据。没有 POST。")
    return raw, manifest


def _canonical(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, list):
        return "[" + ",".join(_canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(key, ensure_ascii=False, separators=(",", ":")) + ":" + _canonical(value[key])
            for key in sorted(value)
        ) + "}"
    raise TransportError("PAYLOAD", "证据含有不能规范化的值。没有 POST。")


def _ack(manifest: dict, status: str, response: dict, clock: Clock) -> dict:
    return {
        "ackSchema": "keyi.weidian-final-price-reverify-ack.v1",
        "status": status,
        "event": REVERIFY_EVENT,
        "idempotencyKey": manifest.get("idempotencyKey"),
        "readbackMatched": True,
        "duplicate": status == "duplicate",
        "pendingCleared": False,
        "vpsBatchId": response.get("vpsBatchId"),
        "vpsGeneratedAt": response.get("vpsGeneratedAt"),
        "sourceGeneratedAt": response.get("sourceGeneratedAt"),
        "sourceLedgerVersion": response.get("sourceLedgerVersion"),
        "sourceLedgerSha256": response.get("sourceLedgerSha256"),
        "contentSha256": response.get("contentSha256"),
        "evidenceSha256": response.get("evidenceSha256"),
        "evidencePackSha256": response.get("evidencePackSha256"),
        "verifiedAt": response.get("verifiedAt"),
        "validUntil": response.get("validUntil"),
        "staleAfterUpdated": response.get("staleAfterUpdated"),
        "historicalExcludedDates": response.get("historicalExcludedDates"),
        "nHistoricalExcluded": response.get("nHistoricalExcluded"),
        "nCellsVerified": response.get("nCellsVerified"),
        "batchStaleAfterUnchanged": response.get("batchStaleAfterUnchanged") is True,
        "normalizedPayloadHash": response.get("normalizedPayloadHash"),
        "ackedAt": clock().isoformat(timespec="seconds"),
    }


def _failed(manifest: dict | None, code: str, message: str) -> dict:
    return {
        "ackSchema": "keyi.weidian-final-price-reverify-ack.v1",
        "status": "failed",
        "event": REVERIFY_EVENT,
        "idempotencyKey": None if manifest is None else manifest.get("idempotencyKey"),
        "readbackMatched": False,
        "duplicate": False,
        "pendingCleared": False,
        "errorCode": code,
        "errorMessage": message,
    }


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
