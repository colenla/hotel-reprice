from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

import fcntl

from .errors import TransportError
from .model import ACK_SCHEMA, SUCCESS_STATUSES, Bundle, parse_ts
from .validate import load_stable_bundle

Poster = Callable[[bytes], dict]
Reader = Callable[[list[tuple[str, int, int]]], "Readback"]
Clock = Callable[[], datetime]
IdentityLookup = Callable[[str], dict | None]


@dataclass
class Readback:
    matched: int
    missing: int
    mismatched: int
    vps_batch_id: str | None

    @property
    def ok(self) -> bool:
        return self.missing == 0 and self.mismatched == 0 and self.matched == 88 and bool(self.vps_batch_id)


def apply_once(
    current: Path,
    state: Path,
    poster: Poster,
    reader: Reader,
    clock: Clock,
    lock_path: Path,
    identity_lookup: IdentityLookup | None = None,
) -> dict:
    state.mkdir(parents=True, exist_ok=True)
    lookup = identity_lookup or (lambda _batch: None)
    try:
        with exclusive_lock(lock_path):
            return _apply_locked(current, state, poster, reader, clock, lookup)
    except TransportError as exc:
        ack = _failure(None, exc.code, str(exc))
        if exc.code != "LOCK_BUSY":
            _write_json(state / "attempts" / "last-error.json", ack)
        return ack


def _apply_locked(current: Path, state: Path, poster: Poster, reader: Reader, clock: Clock, identity_lookup: IdentityLookup) -> dict:
    try:
        bundle = load_stable_bundle(current)
    except TransportError as exc:
        ack = _failure(None, exc.code, str(exc))
        _write_json(state / "attempts" / "last-error.json", ack)
        return ack
    try:
        readback = reader(bundle.cells)
    except TransportError as exc:
        return _keep(state, bundle, exc.code, str(exc))
    journal = _read_journal(state, bundle.content_sha)
    if readback.ok:
        same_post = bool(journal and journal.get("posted") and journal.get("idempotencyKey") == bundle.idempotency_key)
        if same_post:
            seen = identity_lookup(journal.get("vpsBatchId") or readback.vps_batch_id or "")
            if not _identity_matches(seen, bundle):
                return _keep(state, bundle, "IDENTITY_UNBOUND", "已经 POST 过，但服务器没有读回匹配的身份。运输侧没有补写。")
            return _success(state, bundle, "delivered_verified", journal.get("vpsBatchId") or readback.vps_batch_id, readback, posted=True, clock=clock)
        identity = identity_lookup(readback.vps_batch_id or "")
        if _identity_matches(identity, bundle):
            return _success(state, bundle, "already_applied", readback.vps_batch_id, readback, posted=False, clock=clock)
        if identity is None:
            return _keep(state, bundle, "IDENTITY_UNBOUND", "价格相同，但没有已绑定的源身份。没有 POST，也没有改 generatedAt 或 staleAfter。")
    if journal is not None and journal.get("posted") and not readback.ok:
        return _keep(state, bundle, "READBACK_MISMATCH", "已经 POST 过，但读回仍不一致。没有再 POST，也没有记 delivered。")
    if parse_ts(bundle.stale_after) <= clock():
        return _keep(state, bundle, "TTL_EXPIRED", "这批传输 TTL 已过。没有改 generatedAt 或 staleAfter。")
    try:
        response = poster(post_body(bundle))
    except TransportError as exc:
        return _keep(state, bundle, exc.code, str(exc))
    if response.get("halved") is True:
        return _keep(state, bundle, "HALVED", "接价响应声称又折了一次。没有记 delivered。")
    vps_batch = response.get("batchId")
    if not isinstance(vps_batch, str) or not vps_batch:
        return _keep(state, bundle, "POST_RESPONSE", "接价响应没有 batchId。没有记 delivered。")
    _write_json(state / "journal" / f"{bundle.content_sha}.json", {
        "posted": True,
        "contentSha256": bundle.content_sha,
        "idempotencyKey": bundle.idempotency_key,
        "vpsBatchId": vps_batch,
        "written": response.get("written"),
        "duplicate": response.get("duplicate"),
    })
    try:
        confirmed = reader(bundle.cells)
    except TransportError as exc:
        return _keep(state, bundle, exc.code, str(exc))
    if not confirmed.ok:
        return _keep(state, bundle, "READBACK_MISMATCH", "POST 之后逐格读回不一致。没有记 delivered。")
    seen = identity_lookup(vps_batch)
    if not _identity_matches(seen, bundle):
        return _keep(state, bundle, "IDENTITY_UNBOUND", "接价事务没有读回匹配的身份。运输侧没有写数据库。")
    return _success(state, bundle, "delivered_verified", vps_batch, confirmed, posted=True, clock=clock)


def post_body(bundle: Bundle) -> bytes:
    """Attach identity for the server transaction. Price bytes stay the manifest payload fields."""
    payload = json.loads(bundle.raw_payload.decode("utf-8"))
    source_generated = bundle.manifest.get("sourceGeneratedAt") or bundle.generated_at
    payload["identity"] = {
        "sourceGeneratedAt": source_generated,
        "sourceLedgerVersion": bundle.ledger_version,
        "sourceLedgerSha256": bundle.ledger_sha,
        "sourceBatchId": bundle.batch_id,
        "contentSha256": bundle.content_sha,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _identity_matches(identity: dict | None, bundle: Bundle) -> bool:
    if not isinstance(identity, dict):
        return False
    source_generated = bundle.manifest.get("sourceGeneratedAt") or bundle.generated_at
    return (
        identity.get("ledgerVersion") == bundle.ledger_version
        and identity.get("ledgerSha") == bundle.ledger_sha
        and identity.get("contentSha") == bundle.content_sha
        and identity.get("sourceGeneratedAt", source_generated) == source_generated
        and identity.get("vpsGeneratedAt", bundle.generated_at) == bundle.generated_at
    )


def _success(state: Path, bundle: Bundle, status: str, vps_batch: str | None, readback: Readback, posted: bool, clock: Clock) -> dict:
    if status not in SUCCESS_STATUSES or not readback.ok:
        return _keep(state, bundle, "READBACK_MISMATCH", "读回未完成。没有记 delivered。")
    if status == "delivered_verified" and not posted:
        return _keep(state, bundle, "READBACK_MISMATCH", "没有 POST 记录，不能记 delivered_verified。")
    now = clock().isoformat(timespec="seconds")
    ack = _base(bundle)
    ack.update({
        "status": status,
        "vpsBatchId": vps_batch,
        "vpsWritten": posted,
        "vpsDuplicate": False if posted else None,
        "readbackMatched": True,
        "deliveredAt": now if status == "delivered_verified" else None,
        "ackedAt": now,
        "pendingCleared": True,
        "cellCheck": {"expected": 88, "matched": readback.matched, "missing": readback.missing, "mismatched": readback.mismatched},
    })
    _write_json(state / "acks" / f"{bundle.batch_id}.json", ack)
    _write_json(state / "acks-by-content" / f"{bundle.content_sha}.json", ack)
    return ack


def _keep(state: Path, bundle: Bundle | None, code: str, message: str) -> dict:
    ack = _failure(bundle, code, message)
    name = bundle.batch_id if bundle else "unknown"
    _write_json(state / "acks" / f"{name}.json", ack)
    return ack


def _failure(bundle: Bundle | None, code: str, message: str) -> dict:
    ack = _base(bundle) if bundle else {"ackSchema": ACK_SCHEMA, "sourceBatchId": None}
    ack.update({
        "status": "failed",
        "deliveryState": "pending",
        "pendingCleared": False,
        "readbackMatched": False,
        "vpsWritten": False,
        "deliveredAt": None,
        "errorCode": code,
        "errorMessage": message,
    })
    return ack


def _base(bundle: Bundle) -> dict:
    return {
        "ackSchema": ACK_SCHEMA,
        "sourceBatchId": bundle.batch_id,
        "sourceLedgerVersion": bundle.ledger_version,
        "sourceLedgerSha256": bundle.ledger_sha,
        "contentSha256": bundle.content_sha,
        "contentHash": bundle.content_sha,
        "payloadFileSha256": bundle.payload_sha,
        "payloadHash": bundle.payload_sha,
        "transportIdempotencyKey": bundle.idempotency_key,
    }


def _read_journal(state: Path, content_sha: str) -> dict | None:
    path = state / "journal" / f"{content_sha}.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise TransportError("LOCK_BUSY", "另一个 writer 还拿着锁。没有 POST。") from exc
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
