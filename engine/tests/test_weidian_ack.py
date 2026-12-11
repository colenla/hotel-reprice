#!/usr/bin/env python3
"""Isolated tests for weidian ACK evaluation and safe pending clear."""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from lib.weidian_ack import clear_pending_if_safe, evaluate_ack, evaluate_inbox, load_source_identity


def _mk_inbox():
    td = Path(tempfile.mkdtemp(prefix="weidian-ack-"))
    cur = td / "current"
    cur.mkdir(parents=True)
    (td / "outbox" / "acks").mkdir(parents=True)
    (td / "delivery" / "acks").mkdir(parents=True)
    (td / "incoming").mkdir(parents=True)
    content = "96a0cda0b8e9d320cfdd746203dc0fcce1817d236108dc2938b61aac3587b349"
    ledger = "fc2e0829e6b74b62411c1498e9371dd6e976a8a027d75a2f3596349b8cbd1c07"
    payload = {
        "contract": "keyi.weidian-final-price.v1",
        "idempotencyKey": "ledger-v8-96a0cda0b8e9d320",
        "generatedAt": "2026-11-20T22:56:41+08:00",
        "staleAfter": "2026-11-20T23:56:41+08:00",
        "currency": "CNY",
        "roomTypes": [],
    }
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode()
    (cur / "weidian_final_price_batch.json").write_bytes(raw)
    payload_sha = hashlib.sha256(raw).hexdigest()
    batch_id = "strategy-v8-testbatch"
    manifest = {
        "batchId": batch_id,
        "contentSha256": content,
        "sourceLedgerVersion": 8,
        "sourceLedgerSha256": ledger,
        "nCells": 88,
    }
    (cur / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (cur / "READY").write_text("x\n", encoding="utf-8")
    # also mirror incoming
    inc = td / "incoming" / batch_id
    shutil.copytree(cur, inc)
    return td, batch_id, content, ledger, payload_sha


class TestAckEvaluate(unittest.TestCase):
    def test_new_schema_bool_readback_ok(self):
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        src = load_source_identity(td, batch_id=batch_id)
        ack = {
            "ackSchema": "keyi.weidian-pricing-delivery-ack.v1",
            "sourceBatchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadFileSha256": payload_sha,
            "payloadHash": payload_sha,
            "status": "already_applied",
            "readbackMatched": True,
            "deliveredAt": None,
            "ackedAt": "2026-11-20T23:17:58+08:00",
            "cellCheck": {"expected": 88, "matched": 88, "missing": 0, "mismatched": 0},
        }
        (td / "outbox" / "PENDING_DELIVERY").write_text(batch_id + "\n")
        ev = evaluate_ack(ack, source=src, pending_batch_id=batch_id)
        self.assertTrue(ev["ok"])
        self.assertTrue(ev["wouldClearPending"])
        self.assertEqual(ev["readbackMatchedType"], "bool")

    def test_bool_true_not_confused_with_int_one_expected(self):
        """readbackMatched=1 (int) must NOT succeed when expected cells is 88."""
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        src = load_source_identity(td, batch_id=batch_id)
        ack = {
            "sourceBatchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadFileSha256": payload_sha,
            "status": "delivered",
            "readbackMatched": 1,
            "deliveredAt": "2026-11-20T23:00:00+08:00",
            "cellCheck": {"expected": 88, "matched": 1},
        }
        ev = evaluate_ack(ack, source=src, pending_batch_id=batch_id)
        self.assertFalse(ev["ok"])

    def test_string_true_rejected(self):
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        src = load_source_identity(td, batch_id=batch_id)
        ack = {
            "sourceBatchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadHash": payload_sha,
            "status": "delivered",
            "readbackMatched": "true",
            "deliveredAt": "2026-11-20T23:00:00+08:00",
        }
        ev = evaluate_ack(ack, source=src, pending_batch_id=batch_id)
        self.assertFalse(ev["ok"])
        self.assertIn("unsupported_type", ev["reasons"][0])

    def test_legacy_int_88_ok(self):
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        src = load_source_identity(td, batch_id=batch_id)
        ack = {
            "sourceBatchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadSha256": payload_sha,
            "status": "already_applied",
            "readbackMatched": 88,
            "deliveredAt": None,
            "verifiedAt": "2026-11-20T23:03:45+08:00",
            "cellCheck": {"expected": 88, "matched": 88, "missing": 0, "mismatched": 0},
        }
        ev = evaluate_ack(ack, source=src, pending_batch_id=batch_id)
        self.assertTrue(ev["ok"], ev)

    def test_race_old_ack_does_not_clear_new_pending(self):
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        src = load_source_identity(td, batch_id=batch_id)
        ack = {
            "sourceBatchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadFileSha256": payload_sha,
            "status": "already_applied",
            "readbackMatched": True,
            "deliveredAt": None,
            "ackedAt": "2026-11-20T23:17:58+08:00",
            "cellCheck": {"expected": 88, "matched": 88, "missing": 0, "mismatched": 0},
        }
        (td / "outbox" / "acks" / f"{batch_id}.json").write_text(json.dumps(ack), encoding="utf-8")
        # PENDING is a *new* batch id
        (td / "outbox" / "PENDING_DELIVERY").write_text("strategy-v9-NEWER\n")
        rep = clear_pending_if_safe(td, dry_run=False)
        self.assertFalse(rep["cleared"])
        self.assertEqual(rep["decision"], "race_ack_batch_ne_pending")
        self.assertEqual((td / "outbox" / "PENDING_DELIVERY").read_text().strip(), "strategy-v9-NEWER")

    def test_delivered_verified_clears_pending(self):
        """Peer production ACKs use status delivered_verified, not delivered."""
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        ack = {
            "ackSchema": "keyi.weidian-pricing-delivery-ack.v1",
            "sourceBatchId": batch_id,
            "batchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadFileSha256": payload_sha,
            "status": "delivered_verified",
            "vpsWritten": True,
            "vpsDuplicate": False,
            "readbackMatched": True,
            "deliveredAt": "2026-11-29T10:00:21+08:00",
            "ackedAt": "2026-11-29T10:00:21+08:00",
            "cellCheck": {"expected": 88, "matched": 88, "missing": 0, "mismatched": 0},
        }
        (td / "outbox" / "acks" / f"{batch_id}.json").write_text(json.dumps(ack), encoding="utf-8")
        (td / "outbox" / "PENDING_DELIVERY").write_text(batch_id + "\n")
        dry = clear_pending_if_safe(td, dry_run=True)
        self.assertEqual(dry["decision"], "would_clear", dry)
        applied = clear_pending_if_safe(td, dry_run=False)
        self.assertTrue(applied["cleared"])
        self.assertFalse((td / "outbox" / "PENDING_DELIVERY").exists())

    def test_clear_pending_when_matched(self):
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        ack = {
            "sourceBatchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadFileSha256": payload_sha,
            "status": "already_applied",
            "readbackMatched": True,
            "deliveredAt": None,
            "ackedAt": "2026-11-20T23:17:58+08:00",
            "cellCheck": {"expected": 88, "matched": 88, "missing": 0, "mismatched": 0},
        }
        (td / "outbox" / "acks" / f"{batch_id}.json").write_text(json.dumps(ack), encoding="utf-8")
        (td / "outbox" / "PENDING_DELIVERY").write_text(batch_id + "\n")
        dry = clear_pending_if_safe(td, dry_run=True)
        self.assertEqual(dry["decision"], "would_clear")
        self.assertTrue((td / "outbox" / "PENDING_DELIVERY").is_file())
        applied = clear_pending_if_safe(td, dry_run=False)
        self.assertTrue(applied["cleared"])
        self.assertFalse((td / "outbox" / "PENDING_DELIVERY").exists())

    def test_insufficient_fields_not_success(self):
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        src = load_source_identity(td, batch_id=batch_id)
        ack = {
            "sourceBatchId": batch_id,
            "status": "already_applied",
            "readbackMatched": True,
            # missing hashes / ledger / ackedAt
        }
        ev = evaluate_ack(ack, source=src, pending_batch_id=batch_id)
        self.assertFalse(ev["ok"])
        self.assertEqual(ev["decision"], "insufficient_fields")



    def test_payloadHash_semantic_diff_ignored_when_file_sha_ok(self):
        td, batch_id, content, ledger, payload_sha = _mk_inbox()
        src = load_source_identity(td, batch_id=batch_id)
        ack = {
            "sourceBatchId": batch_id,
            "sourceLedgerVersion": 8,
            "sourceLedgerSha256": ledger,
            "contentSha256": content,
            "payloadFileSha256": payload_sha,
            "payloadHash": "deadbeef" * 8,  # different semantic / unrelated
            "status": "already_applied",
            "readbackMatched": True,
            "deliveredAt": None,
            "ackedAt": "2026-11-20T23:17:58+08:00",
            "cellCheck": {"expected": 88, "matched": 88, "missing": 0, "mismatched": 0},
        }
        ev = evaluate_ack(ack, source=src, pending_batch_id=batch_id)
        self.assertTrue(ev["ok"], ev)

if __name__ == "__main__":
    unittest.main()
