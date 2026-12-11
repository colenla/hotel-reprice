#!/usr/bin/env python3
"""Offline concurrency / crash-recovery tests for pipeline_sync (no Hostex, no writes)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
import pipeline_sync as sync  # noqa: E402


SH = timezone(timedelta(hours=8))


class PipelineSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        td = Path(self.tmp.name)
        sync.STATE = td
        sync.LOCK_PATH = td / "on_order_pipeline.lock"
        sync.PENDING = td / "pending_on_order_changes.json"
        sync.PROCESSED = td / "processed_on_order_change_ids.json"
        sync.CLAIMS_DIR = td / "claims"
        sync.CYCLE_LEASE = td / "production_cycle_lease.json"
        sync.WRITE_LOCK = td / "write.lock"
        sync.NEST = 0
        sync._LOCK_FD = None

    def tearDown(self):
        self.tmp.cleanup()

    def _item(self, cid, stay="stayA", kind="new"):
        return {
            "change_id": cid,
            "change_kind": kind,
            "stay_key": stay,
            "fingerprint": cid.split(":")[1] if ":" in cid else "fp",
            "room_type": "电竞单人",
            "channel_type": "meituan_hotel",
            "check_in": "2026-11-22",
            "check_out": "2026-11-23",
            "nights_eval": ["2026-11-22"],
            "status_bucket": "active",
        }

    def test_concurrent_append_and_mark_done_no_lost_items(self):
        errors = []

        def appender():
            try:
                for i in range(20):
                    sync.append_pending_items([self._item(f"stayA:fp{i}:new")])
            except Exception as e:
                errors.append(e)

        owner = str(uuid.uuid4())
        sync.append_pending_items([self._item("stayA:fpX:new")])
        sync.claim_change("stayA:fpX:new", owner)

        def marker():
            try:
                # concurrent marks of same id should be safe; also appends race
                for _ in range(5):
                    sync.mark_done("stayA:fpX:new", owner)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=appender) for _ in range(3)] + [threading.Thread(target=marker)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(errors, [])
        open_ids = {it["change_id"] for it in sync.list_open()["items"]}
        # fpX should be gone from open; all appended fp0..19 present unless somehow marked
        self.assertNotIn("stayA:fpX:new", open_ids)
        for i in range(20):
            self.assertIn(f"stayA:fp{i}:new", open_ids)
        self.assertIn("stayA:fpX:new", set(sync.load_processed_unlocked()))

    def test_claim_crash_recovery_after_expiry(self):
        owner1 = "owner-1"
        owner2 = "owner-2"
        sync.append_pending_items([self._item("stayB:fp1:new")])
        r = sync.claim_change("stayB:fp1:new", owner1, lease_s=1)
        self.assertTrue(r["ok"])
        # still valid — owner2 blocked
        r2 = sync.claim_change("stayB:fp1:new", owner2, lease_s=10)
        self.assertFalse(r2["ok"])
        time.sleep(1.1)
        # expired — owner2 can reclaim
        r3 = sync.claim_change("stayB:fp1:new", owner2, lease_s=10)
        self.assertTrue(r3["ok"], r3)
        # owner1 cannot mark-done
        bad = sync.mark_done("stayB:fp1:new", owner1)
        self.assertFalse(bad["ok"])
        good = sync.mark_done("stayB:fp1:new", owner2)
        self.assertTrue(good["ok"])

    def test_processed_blocks_reclaim(self):
        owner = "o"
        sync.append_pending_items([self._item("stayC:fp1:new")])
        sync.claim_change("stayC:fp1:new", owner)
        sync.mark_done("stayC:fp1:new", owner)
        r = sync.claim_change("stayC:fp1:new", owner)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "already_processed")

    def test_distinct_changes_same_stay_unique_event_id(self):
        a = self._item("stayD:fp1:new", stay="stayD", kind="new")
        b = self._item("stayD:fp2:date_change", stay="stayD", kind="date_change")
        b["check_in_before"] = "2026-11-22"
        b["check_out_before"] = "2026-11-23"
        b["check_in"] = "2026-11-23"
        b["check_out"] = "2026-11-24"
        sync.append_pending_items([a, b])
        ea = sync.build_event(a)
        eb = sync.build_event(b)
        self.assertEqual(ea["event_id"], "stayD:fp1:new")
        self.assertEqual(eb["event_id"], "stayD:fp2:date_change")
        self.assertEqual(ea["stay_key"], eb["stay_key"])
        self.assertNotEqual(ea["event_id"], eb["event_id"])

    def test_dual_cycle_owner_second_busy(self):
        t1 = str(uuid.uuid4())
        t2 = str(uuid.uuid4())
        r1 = sync.cycle_acquire(t1, lease_s=60, routine="cron")
        self.assertTrue(r1["ok"], r1)
        r2 = sync.cycle_acquire(t2, lease_s=60, routine="webhook")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"], "cycle_busy")
        # renew keeps ownership
        self.assertTrue(sync.cycle_renew(t1, lease_s=60)["ok"])
        self.assertTrue(sync.cycle_check(t1)["ok"])
        self.assertFalse(sync.cycle_check(t2)["ok"])
        sync.cycle_release(t1)
        r3 = sync.cycle_acquire(t2, lease_s=60)
        self.assertTrue(r3["ok"], r3)

    def test_partial_post_failure_refuses_mark_done(self):
        owner = str(uuid.uuid4())
        sync.append_pending_items([self._item("stayE:fp1:new")])
        sync.claim_change("stayE:fp1:new", owner)
        wr = Path(self.tmp.name) / "write_result.json"
        wr.write_text(json.dumps({
            "live_flag": True,
            "posted": True,
            "write": {"n_fail": 1, "n_ok": 3, "posted": True},
        }))
        res = sync.mark_done("stayE:fp1:new", owner, require_write_result=wr)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "partial_post_failure_not_marking_done")
        # still in pending
        self.assertTrue(any(it["change_id"] == "stayE:fp1:new" for it in sync.list_open()["items"]))
        # success path
        wr.write_text(json.dumps({"live_flag": True, "posted": True, "write": {"n_fail": 0, "n_ok": 4}}))
        res2 = sync.mark_done("stayE:fp1:new", owner, require_write_result=wr)
        self.assertTrue(res2["ok"], res2)

    def test_cycle_grace_blocks_steal_and_write_lock_blocks(self):
        t1 = str(uuid.uuid4())
        t2 = str(uuid.uuid4())
        sync.cycle_acquire(t1, lease_s=1)
        time.sleep(1.05)
        # within grace
        sync.STALE_GRACE_S = 30
        r = sync.cycle_acquire(t2, lease_s=10)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "cycle_grace_wait")
        # past grace but write.lock present
        sync.STALE_GRACE_S = 0
        sync.WRITE_LOCK.write_text("pid=1\n")
        r2 = sync.cycle_acquire(t2, lease_s=10)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"], "write_lock_held_cannot_steal_cycle")
        sync.WRITE_LOCK.unlink()
        r3 = sync.cycle_acquire(t2, lease_s=10)
        self.assertTrue(r3["ok"], r3)

    def test_nested_lock_no_deadlock(self):
        # simulate monitor under lock calling append which locks again
        with sync.pipeline_lock():
            sync.append_pending_items([self._item("stayF:fp1:new")])
        self.assertEqual(sync.list_open()["n_open"], 1)


if __name__ == "__main__":
    unittest.main()
