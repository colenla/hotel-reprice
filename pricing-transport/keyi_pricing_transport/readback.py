from __future__ import annotations

import sqlite3
from pathlib import Path

from .apply import Readback
from .errors import TransportError


def sqlite_reader(database: Path):
    def read(cells: list[tuple[str, int, int]]) -> Readback:
        if not database.is_file():
            raise TransportError("READBACK_UNAVAILABLE", "读回数据库不存在。没有记 delivered。")
        uri = f"file:{database}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as exc:
            raise TransportError("READBACK_UNAVAILABLE", "读回数据库打不开。没有记 delivered。") from exc
        try:
            matched = 0
            missing = 0
            mismatched = 0
            batches: set[str] = set()
            for date, room, fen in cells:
                row = conn.execute(
                    "SELECT price_fen, batch_id FROM weidian_final_prices WHERE room_type_source_id = ? AND date = ?",
                    (f"hostex_room_type:{room}", date),
                ).fetchone()
                if row is None:
                    missing += 1
                    continue
                if row[0] != fen or not isinstance(row[1], str) or not row[1]:
                    mismatched += 1
                    continue
                matched += 1
                batches.add(row[1])
        finally:
            conn.close()
        if len(batches) != 1:
            return Readback(matched=0, missing=missing, mismatched=mismatched + matched, vps_batch_id=None)
        return Readback(matched=matched, missing=missing, mismatched=mismatched, vps_batch_id=next(iter(batches)))
    return read


def sqlite_identity(database: Path):
    """Read the binding written by a successful reverify. Missing table or row is unbound, not a price match."""

    def lookup(batch_id: str) -> dict | None:
        if not database.is_file():
            return None
        uri = f"file:{database}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True)
        except sqlite3.Error:
            return None
        try:
            try:
                row = conn.execute(
                    """SELECT source_ledger_version, source_ledger_sha256, content_sha256, source_generated_at, vps_generated_at
                       FROM weidian_price_identity WHERE vps_batch_id = ?""",
                    (batch_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "ledgerVersion": row[0],
            "ledgerSha": row[1],
            "contentSha": row[2],
            "sourceGeneratedAt": row[3],
            "vpsGeneratedAt": row[4],
        }

    return lookup
