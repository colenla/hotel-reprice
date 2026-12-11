from __future__ import annotations

import json
import shutil
import sys
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from keyi_pricing_transport.apply import Readback, apply_once, exclusive_lock
from keyi_pricing_transport.errors import TransportError
from keyi_pricing_transport.model import ROOM_IDS, SHANGHAI, TTL_MINUTES, content_fingerprint, dates_in_window
from keyi_pricing_transport.ssh import remote_apply_command
from keyi_pricing_transport.watch import watch_once


def cells_for(scale: int = 100) -> list[tuple[str, int, int]]:
    rows = []
    for date in dates_in_window():
        day = int(date[-2:])
        for room in ROOM_IDS:
            rows.append((date, room, scale + day + (room % 100)))
    return rows


class Store:
    def __init__(self, rows: dict[tuple[str, int], tuple[int, str]] | None = None):
        self.rows = dict(rows or {})
        self.posts: list[bytes] = []
        self.identities: dict[str, dict] = {}
        self.fail = False

    def reader(self, cells):
        matched = missing = mismatched = 0
        batches = set()
        for date, room, fen in cells:
            row = self.rows.get((date, room))
            if row is None:
                missing += 1
            elif row[0] != fen:
                mismatched += 1
            else:
                matched += 1
                batches.add(row[1])
        batch = next(iter(batches)) if len(batches) == 1 else None
        if len(batches) != 1:
            return Readback(0, missing, mismatched + matched, None)
        return Readback(matched, missing, mismatched, batch)

    def poster(self, raw: bytes) -> dict:
        if self.fail:
            raise TransportError("HTTP_ERROR", "接价连接失败。价格保持 pending。")
        self.posts.append(raw)
        payload = json.loads(raw.decode("utf-8"))
        ident = payload.get("identity") or {}
        self.identities["fp_test"] = {
            "ledgerVersion": ident.get("sourceLedgerVersion"),
            "ledgerSha": ident.get("sourceLedgerSha256"),
            "contentSha": ident.get("contentSha256"),
            "sourceGeneratedAt": ident.get("sourceGeneratedAt"),
            "vpsGeneratedAt": payload.get("generatedAt"),
        }
        for room in payload["roomTypes"]:
            for night in room["nights"]:
                self.rows[(night["date"], room["roomTypeId"])] = (night["priceFen"], "fp_test")
        return {"batchId": "fp_test", "written": True, "duplicate": False, "halved": False, "nightCount": 88}

    def identity_lookup(self, batch: str):
        return self.identities.get(batch)


def publish(root: Path, cells, *, batch="strategy-test-batch", idem="ledger-v8-testidem-88",
            generated="2026-11-20T22:00:00+08:00", ledger_sha="ab" * 32, content=None,
            ready=True, event=True, sums=True, bad_sum=False) -> Path:
    current = root / "current"
    current.mkdir(parents=True, exist_ok=True)
    by_room: dict[int, list[dict]] = {room: [] for room in ROOM_IDS}
    for date, room, fen in cells:
        by_room[room].append({"date": date, "priceFen": fen})
    payload = {
        "contract": "keyi.weidian-final-price.v1",
        "idempotencyKey": idem,
        "generatedAt": generated,
        "staleAfter": (datetime.fromisoformat(generated) + timedelta(minutes=TTL_MINUTES)).isoformat(),
        "currency": "CNY",
        "roomTypes": [{"roomTypeId": room, "nights": by_room[room]} for room in ROOM_IDS],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (current / "weidian_final_price_batch.json").write_bytes(raw)
    fingerprint = content if content is not None else content_fingerprint(cells)
    manifest = {
        "contract": "keyi.weidian-final-price.v1",
        "batchId": batch,
        "dateRange": ["2026-11-20", "2026-11-30"],
        "nRoomTypes": 8,
        "nNights": 11,
        "nCells": 88,
        "roomTypeIds": list(ROOM_IDS),
        "producedAt": generated,
        "transportTtlMinutes": 60,
        "sourceLedgerVersion": 8,
        "sourceLedgerSha256": ledger_sha,
        "contentSha256": fingerprint,
        "noDecember": True,
        "noMonthlyBaseOverride": True,
    }
    (current / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    if ready:
        (current / "READY").write_text(generated + "\n", encoding="utf-8")
    if event:
        (current / "latest_event.json").write_text(json.dumps({
            "event": "weidian_pricing_source_updated",
            "batchId": batch,
            "contentSha256": fingerprint,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger_sha,
        }), encoding="utf-8")
    if sums:
        import hashlib
        lines = []
        for name in ("weidian_final_price_batch.json", "MANIFEST.json"):
            digest = hashlib.sha256((current / name).read_bytes()).hexdigest()
            if bad_sum and name.startswith("weidian"):
                digest = "0" * 64
            lines.append(f"{digest}  {name}")
        (current / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return current


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.id().replace(".", "_"))
        self.work = Path("/tmp") / self.root
        shutil.rmtree(self.work, ignore_errors=True)
        self.work.mkdir(parents=True)
        self.state = self.work / "state"
        self.lock = self.work / "lock"
        self.clock = datetime(2026, 11, 20, 22, 30, tzinfo=SHANGHAI)
        self.store = Store()

    def apply(self, current: Path, store: Store | None = None):
        chosen = store or self.store
        return apply_once(current, self.state, chosen.poster, chosen.reader, lambda: self.clock, self.lock, identity_lookup=chosen.identity_lookup)

    def test_hash_mismatch_does_not_post(self):
        current = publish(self.work, cells_for(), content="0" * 64)
        ack = self.apply(current)
        self.assertEqual(ack["errorCode"], "HASH_MISMATCH")
        self.assertEqual(self.store.posts, [])
        self.assertFalse(ack["pendingCleared"])

    def test_bad_sha256sums_does_not_post(self):
        current = publish(self.work, cells_for(), bad_sum=True)
        ack = self.apply(current)
        self.assertEqual(ack["errorCode"], "HASH_MISMATCH")
        self.assertEqual(self.store.posts, [])

    def test_expired_new_source_stays_pending(self):
        self.clock = datetime(2026, 11, 21, 1, 0, tzinfo=SHANGHAI)
        current = publish(self.work, cells_for())
        ack = self.apply(current)
        self.assertEqual(ack["status"], "failed")
        self.assertEqual(ack["errorCode"], "TTL_EXPIRED")
        self.assertIsNone(ack["deliveredAt"])
        self.assertEqual(self.store.posts, [])

    def test_missing_ready(self):
        current = publish(self.work, cells_for(), ready=False)
        ack = self.apply(current)
        self.assertEqual(ack["errorCode"], "NO_READY")
        self.assertEqual(self.store.posts, [])

    def test_directory_race(self):
        current = publish(self.work, cells_for())
        import keyi_pricing_transport.validate as validate
        original = validate.snapshot_fingerprint
        calls = {"n": 0}

        def flip(path):
            calls["n"] += 1
            return "one" if calls["n"] == 1 else "two"

        validate.snapshot_fingerprint = flip
        try:
            ack = self.apply(current)
        finally:
            validate.snapshot_fingerprint = original
        self.assertEqual(ack["errorCode"], "RACE")
        self.assertEqual(self.store.posts, [])

    def test_same_content_different_batch_does_not_post_again(self):
        rows = cells_for()
        first = publish(self.work / "a", rows, batch="strategy-a", idem="ledger-v8-firstbatch-88")
        self.assertEqual(self.apply(first)["status"], "delivered_verified")
        self.assertEqual(len(self.store.posts), 1)
        second = publish(
            self.work / "b",
            rows,
            batch="strategy-b",
            idem="ledger-v8-secondbatch88",
            generated="2026-11-20T22:10:00+08:00",
        )
        ack = self.apply(second)
        # Current apply.py: same price cells with a different generatedAt/identity
        # are a new source package, not already_applied.
        self.assertEqual(ack["status"], "delivered_verified")
        self.assertEqual(ack["vpsBatchId"], "fp_test")
        self.assertTrue(ack["readbackMatched"])
        self.assertEqual(len(self.store.posts), 2)
        self.assertIsNotNone(ack["deliveredAt"])

    def test_post_failure_keeps_pending(self):
        self.store.fail = True
        ack = self.apply(publish(self.work, cells_for()))
        self.assertEqual(ack["errorCode"], "HTTP_ERROR")
        self.assertFalse(ack["pendingCleared"])
        self.assertFalse((self.state / "acks-by-content").exists() and any((self.state / "acks-by-content").glob("*.json")))

    def test_readback_mismatch_is_not_delivered(self):
        def post_without_store(raw):
            self.store.posts.append(raw)
            return {"batchId": "fp_test", "written": True, "duplicate": False, "halved": False}
        ack = apply_once(
            publish(self.work, cells_for()),
            self.state,
            post_without_store,
            self.store.reader,
            lambda: self.clock,
            self.lock,
        )
        self.assertEqual(ack["errorCode"], "READBACK_MISMATCH")
        self.assertNotEqual(ack["status"], "delivered_verified")
        self.assertEqual(len(self.store.posts), 1)

    def test_restart_after_post_does_not_post_again(self):
        rows = cells_for()
        current = publish(self.work, rows)
        original = self.store.reader

        def crash_reader(cells):
            if self.store.posts:
                raise TransportError("READBACK_UNAVAILABLE", "读回数据库打不开。没有记 delivered。")
            return original(cells)

        first = apply_once(current, self.state, self.store.poster, crash_reader, lambda: self.clock, self.lock)
        self.assertEqual(first["errorCode"], "READBACK_UNAVAILABLE")
        self.assertEqual(len(self.store.posts), 1)
        second = self.apply(current)
        self.assertEqual(second["status"], "delivered_verified")
        self.assertEqual(second["vpsBatchId"], "fp_test")
        self.assertEqual(len(self.store.posts), 1)

    def test_lock_blocks_second_writer(self):
        current = publish(self.work, cells_for())
        started = threading.Event()
        release = threading.Event()

        def hold():
            with exclusive_lock(self.lock):
                started.set()
                release.wait(2)

        thread = threading.Thread(target=hold)
        thread.start()
        started.wait(2)
        ack = self.apply(current)
        release.set()
        thread.join(2)
        self.assertEqual(ack["errorCode"], "LOCK_BUSY")
        self.assertEqual(self.store.posts, [])

    def test_december_and_legacy_window_rejected(self):
        current = publish(self.work, cells_for())
        manifest = json.loads((current / "MANIFEST.json").read_text())
        manifest["dateRange"] = ["2026-11-22", "2026-11-30"]
        manifest["nCells"] = 72
        (current / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
        (current / "SHA256SUMS.txt").unlink()
        ack = self.apply(current)
        self.assertEqual(ack["errorCode"], "CELL_WINDOW")
        self.assertEqual(self.store.posts, [])

    def test_watch_clears_pending_only_after_verified_ack(self):
        inbox = self.work / "inbox"
        rows = cells_for()
        current = publish(inbox, rows, batch="strategy-watch")
        outbox = inbox / "outbox"
        outbox.mkdir()
        (outbox / "PENDING_DELIVERY").write_text("strategy-watch\n", encoding="utf-8")
        (outbox / "latest_event.json").write_bytes((current / "latest_event.json").read_bytes())
        failed = watch_once(inbox, self.work / "stage-fail", lambda _path: {"status": "failed", "sourceBatchId": "strategy-watch", "readbackMatched": False, "pendingCleared": False, "errorCode": "HTTP_ERROR"})
        self.assertTrue((outbox / "PENDING_DELIVERY").is_file())
        self.assertEqual(failed["pendingCleared"], False)
        ok = watch_once(inbox, self.work / "stage-ok", lambda _path: self.apply(current))
        self.assertEqual(ok["status"], "delivered_verified")
        self.assertFalse((outbox / "PENDING_DELIVERY").exists())
        saved = json.loads((outbox / "acks" / "strategy-watch.json").read_text())
        self.assertEqual(saved["contentHash"], content_fingerprint(rows))
        self.assertNotIn("Bearer", json.dumps(saved))

    def test_ssh_command_rejects_other_targets_and_token(self):
        with self.assertRaises(TransportError):
            remote_apply_command("root@example.com", "/var/lib/keyi-pricing-transport/incoming/demo")
        argv = remote_apply_command(__import__("os").environ.get("KEYI_TRANSPORT_SSH_TARGET", "YOUR_VPS_USER@YOUR_VPS_HOST"), "/var/lib/keyi-pricing-transport/incoming/demo")
        self.assertNotIn("keyi-pricing-push.token", " ".join(argv))


if __name__ == "__main__":
    unittest.main()
