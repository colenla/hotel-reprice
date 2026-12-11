from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
CONTRACT = "keyi.weidian-final-price.v1"
ACK_SCHEMA = "keyi.weidian-pricing-delivery-ack.v1"
REVERIFY_CONTRACT = "keyi.weidian-final-price-reverify.v1"
REVERIFY_EVENT = "weidian_pricing_reverify_requested"

def _window_config() -> dict:
    """Load the optional ministore date/room window. Placeholder ids only in this tree."""
    import os
    from pathlib import Path
    default = Path(__file__).resolve().parents[2] / "config" / "ministore_window.example.json"
    # parents[2] from keyi_pricing_transport/model.py is pricing-transport/; repo is parents[3]
    repo_default = Path(__file__).resolve().parents[3] / "config" / "ministore_window.example.json"
    path = Path(os.environ.get("KEYI_TRANSPORT_WINDOW_FILE", str(repo_default if repo_default.is_file() else default)))
    return json.loads(path.read_text(encoding="utf-8"))

def _W() -> dict:
    return _window_config()

ROOM_IDS = tuple(int(x) for x in _W()["room_type_ids"])
DATE_START = str(_W()["date_start"])
DATE_END = str(_W()["date_end"])
def _expected_cells(cfg: dict, room_ids, date_start: str, date_end: str) -> int:
    if "expected_cells" in cfg:
        return int(cfg["expected_cells"])
    from datetime import datetime as _dt, timedelta as _td
    a = _dt.strptime(date_start, "%Y-%m-%d").date()
    b = _dt.strptime(date_end, "%Y-%m-%d").date()
    return ((b - a).days + 1) * len(room_ids)

EXPECTED_CELLS = _expected_cells(_W(), ROOM_IDS, DATE_START, DATE_END)

TTL_MINUTES = int(_W().get("ttl_minutes", 60))
ALLOWED_ENDPOINT = str(_W().get("endpoint", "http://127.0.0.1:18081/api/pricing/ministore-final"))
ALLOWED_REVERIFY_ENDPOINT = str(_W().get("reverify_endpoint", "http://127.0.0.1:18081/api/pricing/ministore-final-reverify"))
ALLOWED_SSH_TARGET = str(__import__("os").environ.get("KEYI_TRANSPORT_SSH_TARGET", _W().get("ssh_target", "YOUR_VPS_USER@YOUR_VPS_HOST")))
ALLOWED_TOP = frozenset({"contract", "idempotencyKey", "generatedAt", "staleAfter", "currency", "roomTypes"})
ALLOWED_ROOM = frozenset({"roomTypeId", "nights"})
ALLOWED_NIGHT = frozenset({"date", "priceFen"})
SUCCESS_STATUSES = frozenset({"delivered_verified", "already_applied"})


def dates_in_window() -> list[str]:
    start = datetime.strptime(DATE_START, "%Y-%m-%d").date()
    end = datetime.strptime(DATE_END, "%Y-%m-%d").date()
    out = []
    cur = start
    while cur <= end:
        out.append(cur.isoformat())
        cur = cur + timedelta(days=1)
    return out


def parse_ts(value: str) -> datetime:
    from .errors import TransportError
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise TransportError("TIMESTAMP", "时间必须是带时区的 ISO8601。") from exc
    if parsed.tzinfo is None:
        raise TransportError("TIMESTAMP", "时间缺少时区。")
    return parsed.astimezone(SHANGHAI)


def content_fingerprint(cells: list[tuple[str, int, int]]) -> str:
    """Date-major export order. This is not the payload file sha256."""
    found = {(date, room): fen for date, room, fen in cells}
    ordered = []
    for date in dates_in_window():
        for room in ROOM_IDS:
            if (date, room) not in found:
                from .errors import TransportError
                raise TransportError("CELL_WINDOW", "导出行序缺少窗口内的格。")
            ordered.append({"roomTypeId": room, "date": date, "priceFen": found[(date, room)]})
    blob = json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@dataclass
class Bundle:
    batch_id: str
    ledger_version: int
    ledger_sha: str
    content_sha: str
    payload_sha: str
    idempotency_key: str
    generated_at: str
    stale_after: str
    raw_payload: bytes
    cells: list[tuple[str, int, int]]
    manifest: dict[str, Any]

    @property
    def identity(self) -> tuple[int, str, str]:
        return (self.ledger_version, self.ledger_sha, self.content_sha)


def ttl_deadline(generated_at: str, minutes: int = TTL_MINUTES) -> datetime:
    return parse_ts(generated_at) + timedelta(minutes=minutes)
