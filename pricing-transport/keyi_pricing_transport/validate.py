from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import TransportError
from .model import (
    ALLOWED_NIGHT,
    ALLOWED_ROOM,
    ALLOWED_TOP,
    CONTRACT,
    DATE_END,
    DATE_START,
    EXPECTED_CELLS,
    ROOM_IDS,
    TTL_MINUTES,
    Bundle,
    content_fingerprint,
    dates_in_window,
    parse_ts,
    sha256_bytes,
    ttl_deadline,
)


def load_bundle(current: Path) -> Bundle:
    ready = current / "READY"
    if not ready.is_file():
        raise TransportError("NO_READY", "current 没有 READY。没有 POST。")
    event_path = current / "latest_event.json"
    if not event_path.is_file():
        raise TransportError("NO_EVENT", "没有 latest_event.json。没有把目录当成已发布事件。")
    payload_path = current / "weidian_final_price_batch.json"
    manifest_path = current / "MANIFEST.json"
    if not payload_path.is_file() or not manifest_path.is_file():
        raise TransportError("INCOMPLETE", "缺少合同 JSON 或 MANIFEST。没有 POST。")
    payload_raw = payload_path.read_bytes()
    manifest_raw = manifest_path.read_bytes()
    ready_text = ready.read_text(encoding="utf-8").strip()
    event_raw = event_path.read_bytes()
    _reject_sums(current, {
        "weidian_final_price_batch.json": sha256_bytes(payload_raw),
        "MANIFEST.json": sha256_bytes(manifest_raw),
    })
    try:
        payload = json.loads(payload_raw.decode("utf-8"))
        manifest = json.loads(manifest_raw.decode("utf-8"))
        event = json.loads(event_raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise TransportError("HASH_MISMATCH", "JSON 无法解析。没有 POST。") from exc
    bundle = _validate(payload, payload_raw, manifest, ready_text, event)
    return bundle


def snapshot_fingerprint(current: Path) -> str:
    parts = []
    for name in ("weidian_final_price_batch.json", "MANIFEST.json", "READY", "latest_event.json"):
        path = current / name
        parts.append(sha256_bytes(path.read_bytes()) if path.is_file() else "missing")
    return "|".join(parts)


def load_stable_bundle(current: Path) -> Bundle:
    first = snapshot_fingerprint(current)
    bundle = load_bundle(current)
    second = snapshot_fingerprint(current)
    if first != second:
        raise TransportError("RACE", "读取期间 current 变了。没有 POST。")
    return bundle


def _reject_sums(current: Path, expected: dict[str, str]) -> None:
    sums = current / "SHA256SUMS.txt"
    if not sums.is_file():
        return
    seen: dict[str, str] = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        bits = text.split()
        if len(bits) < 2:
            raise TransportError("HASH_MISMATCH", "SHA256SUMS 有无法识别的行。")
        seen[bits[-1].lstrip("*")] = bits[0]
    for name, digest in expected.items():
        if seen.get(name) != digest:
            raise TransportError("HASH_MISMATCH", f"{name} 的文件摘要与 SHA256SUMS 不一致。没有 POST。")


def _validate(payload: Any, raw: bytes, manifest: Any, ready_text: str, event: Any) -> Bundle:
    if not isinstance(payload, dict) or not isinstance(manifest, dict) or not isinstance(event, dict):
        raise TransportError("INCOMPLETE", "合同、MANIFEST 或事件不是对象。")
    unknown = set(payload) - ALLOWED_TOP
    if unknown:
        raise TransportError("PAYLOAD", "合同含有不允许的字段。没有 POST。")
    if payload.get("contract") != CONTRACT or manifest.get("contract") != CONTRACT:
        raise TransportError("PAYLOAD", "contract 必须是 keyi.weidian-final-price.v1。")
    if payload.get("currency") != "CNY":
        raise TransportError("PAYLOAD", "币种只能是 CNY。")
    batch_id = manifest.get("batchId")
    if not isinstance(batch_id, str) or not batch_id:
        raise TransportError("INCOMPLETE", "MANIFEST 没有 batchId。")
    for key in ("sourceLedgerVersion", "sourceLedgerSha256", "contentSha256", "producedAt", "dateRange", "roomTypeIds", "nCells"):
        if key not in manifest:
            raise TransportError("INCOMPLETE", f"MANIFEST 缺少 {key}。没有编造。")
    if manifest.get("noDecember") is not True or manifest.get("noMonthlyBaseOverride") is not True:
        raise TransportError("SOURCE_POLICY", "源没有明确拒绝 12 月和月基覆盖。没有 POST。")
    if manifest.get("transportTtlMinutes") != TTL_MINUTES:
        raise TransportError("TTL_POLICY", "传输 TTL 必须是清单里的 60 分钟。没有改写 generatedAt。")
    ledger_version = manifest["sourceLedgerVersion"]
    ledger_sha = manifest["sourceLedgerSha256"]
    content_sha = manifest["contentSha256"]
    if not isinstance(ledger_version, int) or isinstance(ledger_version, bool):
        raise TransportError("INCOMPLETE", "sourceLedgerVersion 必须是整数。")
    if not _hex64(ledger_sha) or not _hex64(content_sha):
        raise TransportError("HASH_MISMATCH", "ledger 或 content 摘要不是 64 位十六进制。")
    if manifest.get("dateRange") != [DATE_START, DATE_END]:
        raise TransportError("CELL_WINDOW", "日期窗口只能是 2026-11-20 到 2026-11-30。")
    if manifest.get("roomTypeIds") != list(ROOM_IDS) or manifest.get("nCells") != EXPECTED_CELLS:
        raise TransportError("CELL_WINDOW", "只接受 8 个房型共 88 格。")
    if manifest.get("nNights") not in (None, 11) or manifest.get("nRoomTypes") not in (None, 8):
        raise TransportError("CELL_WINDOW", "房型数或晚数与 88 格不一致。")
    produced = manifest["producedAt"]
    if ready_text != produced:
        raise TransportError("READY_MISMATCH", "READY 与 producedAt 不一致。没有 POST。")
    if event.get("event") != "weidian_pricing_source_updated":
        raise TransportError("NO_EVENT", "事件名不是 weidian_pricing_source_updated。")
    if event.get("batchId") != batch_id or event.get("contentSha256") != content_sha:
        raise TransportError("EVENT_MISMATCH", "事件与 MANIFEST 的批次或 contentSha256 不一致。")
    if event.get("sourceLedgerVersion") not in (None, ledger_version) or event.get("sourceLedgerSha256") not in (None, ledger_sha):
        raise TransportError("EVENT_MISMATCH", "事件里的 ledger 与 MANIFEST 不一致。")
    idem = payload.get("idempotencyKey")
    if not isinstance(idem, str) or not _idem(idem):
        raise TransportError("PAYLOAD", "idempotencyKey 不符合既有接价契约。")
    generated_at = payload.get("generatedAt")
    stale_after = payload.get("staleAfter")
    if generated_at != produced:
        raise TransportError("TTL_POLICY", "generatedAt 与清单 producedAt 不一致。没有改写时间。")
    if ttl_deadline(generated_at) != parse_ts(stale_after):
        raise TransportError("TTL_POLICY", "staleAfter 不是 generatedAt 加 60 分钟。没有续 TTL。")
    cells = _cells(payload)
    fingerprint = content_fingerprint(cells)
    if fingerprint != content_sha:
        raise TransportError("HASH_MISMATCH", "contentSha256 与导出行序格指纹不一致。没有用文件 sha 代替。")
    return Bundle(
        batch_id=batch_id,
        ledger_version=ledger_version,
        ledger_sha=ledger_sha,
        content_sha=content_sha,
        payload_sha=sha256_bytes(raw),
        idempotency_key=idem,
        generated_at=generated_at,
        stale_after=stale_after,
        raw_payload=raw,
        cells=cells,
        manifest=manifest,
    )


def _cells(payload: dict[str, Any]) -> list[tuple[str, int, int]]:
    rooms = payload.get("roomTypes")
    if not isinstance(rooms, list) or len(rooms) != 8:
        raise TransportError("CELL_WINDOW", "roomTypes 必须是 8 个。")
    found: dict[tuple[str, int], int] = {}
    seen_ids = []
    allowed_dates = set(dates_in_window())
    for room in rooms:
        if not isinstance(room, dict) or set(room) - ALLOWED_ROOM:
            raise TransportError("PAYLOAD", "房型条目含有不允许的字段。")
        room_id = room.get("roomTypeId")
        if room_id not in ROOM_IDS:
            raise TransportError("CELL_WINDOW", "出现了窗口外的房型。")
        seen_ids.append(room_id)
        nights = room.get("nights")
        if not isinstance(nights, list):
            raise TransportError("CELL_WINDOW", "nights 必须是数组。")
        for night in nights:
            if not isinstance(night, dict) or set(night) - ALLOWED_NIGHT:
                raise TransportError("PAYLOAD", "每晚只能有 date 和 priceFen。")
            date = night.get("date")
            fen = night.get("priceFen")
            if date not in allowed_dates:
                raise TransportError("CELL_WINDOW", "出现了 11 月 20 日至 30 日以外的日期。没有伪造 12 月。")
            if not isinstance(fen, int) or isinstance(fen, bool) or fen < 0 or fen > 10_000_000:
                raise TransportError("PAYLOAD", "priceFen 必须是已经折过的非负整数分。")
            if (date, room_id) in found:
                raise TransportError("CELL_WINDOW", "同一房型同一晚重复。")
            found[(date, room_id)] = fen
    if seen_ids != list(ROOM_IDS) or len(found) != EXPECTED_CELLS:
        raise TransportError("CELL_WINDOW", "不是按 8 房型、11 晚排好的 88 格。")
    return [(date, room, found[(date, room)]) for date in dates_in_window() for room in ROOM_IDS]


def _hex64(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def _idem(value: str) -> bool:
    if len(value) < 8 or len(value) > 80:
        return False
    return all(ch.isalnum() or ch in "._:-" for ch in value)
