#!/usr/bin/env python3
"""Weidian complete-window default, production gate, and handoff status."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.weidian_export import (
    DATE_HI_DEFAULT,
    DATE_LO_DEFAULT,
    PRODUCTION_NCELLS,
    VERIFIED_V41_BATCH_ID,
    VERIFIED_V41_CONTENT_SHA256,
    build_rows_from_ledger,
    no_december_flag,
    publish_weidian_final_from_ledger,
)
from lib.weidian_handoff_status import evaluate_handoff_status

ROOMS = ["电竞大床", "电竞双人", "电竞四人", "电竞单人", "豪华单人", "豪华浴缸", "商务大床", "商务双床"]
PROD_INBOX = Path("./var/ministore-inbox")
PROD_LEDGER = ROOT / "state" / "strategy_ledger_v1.json"


def _fill_cells(date_lo="2026-11-20", date_hi="2026-12-31", p=300, extra=None):
    cells = {}
    d0 = date.fromisoformat(date_lo)
    d1 = date.fromisoformat(date_hi)
    d = d0
    while d <= d1:
        ds = d.isoformat()
        for rt in ROOMS:
            cells[f"{ds}|{rt}"] = {
                "stay_date": ds,
                "room_type": rt,
                "P_strategy": p,
                "P_monthly_or_temp_base": p,
            }
        d += timedelta(days=1)
    if extra:
        cells.update(extra)
    return cells


def _ledger(path: Path, cells, version=1):
    path.write_text(json.dumps({"version": version, "cells": cells, "updated_at": "2026-11-29T15:00:00+08:00"}, ensure_ascii=False))
    return path


class TestCompleteWindowDefaults(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="weidian-complete-"))
        self.st = self.td / "state"
        self.inbox = self.td / "inbox"
        self.st.mkdir()
        self.inbox.mkdir()
        self._old = {
            "HOSTEX_REPRICE_STATE": os.environ.get("HOSTEX_REPRICE_STATE"),
            "HOSTEX_WEIDIAN_INBOX": os.environ.get("HOSTEX_WEIDIAN_INBOX"),
        }
        os.environ["HOSTEX_REPRICE_STATE"] = str(self.st)
        os.environ["HOSTEX_WEIDIAN_INBOX"] = str(self.inbox)

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.td, ignore_errors=True)

    def test_defaults_are_complete_window(self):
        self.assertEqual(DATE_LO_DEFAULT, "2026-11-20")
        self.assertEqual(DATE_HI_DEFAULT, "2026-12-31")
        self.assertFalse(no_december_flag("2026-12-31"))
        self.assertFalse(no_december_flag("2026-12-01"))
        self.assertTrue(no_december_flag("2026-11-30"))

    def test_default_publishes_336_when_cells_exist(self):
        ledger = _ledger(self.st / "strategy_ledger_v1.json", _fill_cells())
        res = publish_weidian_final_from_ledger(ledger, trigger="t-default")
        self.assertTrue(res["published"], res)
        self.assertEqual(res["signal"]["nCells"], PRODUCTION_NCELLS)
        self.assertEqual(res["signal"]["dateRange"], ["2026-11-20", "2026-12-31"])
        man = json.loads((self.inbox / "current" / "MANIFEST.json").read_text())
        self.assertEqual(man["nCells"], 336)
        self.assertEqual(man["nNights"], 42)
        self.assertEqual(man["dateRange"], ["2026-11-20", "2026-12-31"])
        self.assertFalse(man["noDecember"])
        self.assertTrue((self.inbox / "outbox" / "PENDING_DELIVERY").is_file())

    def test_noDecember_false_on_complete(self):
        ledger = _ledger(self.st / "strategy_ledger_v1.json", _fill_cells())
        res = publish_weidian_final_from_ledger(ledger, trigger="t-nodec")
        man = json.loads((self.inbox / "current" / "MANIFEST.json").read_text())
        self.assertFalse(man["noDecember"])
        self.assertFalse(res["signal"].get("noDecember", no_december_flag("2026-12-31")))

    def test_test_inbox_may_publish_explicit_truncated_range(self):
        ledger = _ledger(self.st / "strategy_ledger_v1.json", _fill_cells(date_hi="2026-11-30"))
        res = publish_weidian_final_from_ledger(
            ledger, trigger="t-88", date_lo="2026-11-20", date_hi="2026-11-30"
        )
        self.assertTrue(res["published"], res)
        man = json.loads((self.inbox / "current" / "MANIFEST.json").read_text())
        self.assertEqual(man["nCells"], 88)
        self.assertTrue(man["noDecember"])

    def test_january_dates_never_in_rows(self):
        extra = _fill_cells(date_lo="2027-01-01", date_hi="2027-01-31", p=400)
        cells = _fill_cells()
        cells.update(extra)
        ledger_obj = {"version": 41, "cells": cells}
        rows = build_rows_from_ledger(ledger_obj, date_lo="2026-11-20", date_hi="2026-12-31")
        self.assertEqual(len(rows), 336)
        self.assertFalse(any(r["stay_date"].startswith("2027") for r in rows))
        self.assertEqual(min(r["stay_date"] for r in rows), "2026-11-20")
        self.assertEqual(max(r["stay_date"] for r in rows), "2026-12-31")

    def test_production_inbox_rejects_truncated_11_30(self):
        import lib.weidian_export as we
        fake_prod = self.td / "fake-prod-inbox"
        fake_prod.mkdir()
        old = we.PRODUCTION_INBOX_ROOT
        old_lo, old_hi, old_n = we.PRODUCTION_DATE_LO, we.PRODUCTION_DATE_HI, we.PRODUCTION_NCELLS
        we.PRODUCTION_INBOX_ROOT = fake_prod
        we.PRODUCTION_DATE_LO, we.PRODUCTION_DATE_HI, we.PRODUCTION_NCELLS = "2026-11-20", "2026-12-31", 336
        try:
            os.environ.pop("HOSTEX_WEIDIAN_INBOX", None)
            ledger = _ledger(self.st / "strategy_ledger_v1.json", _fill_cells(date_hi="2026-11-30"))
            # Call via module object so PRODUCTION_* mutations apply even if
            # another test wiped/reimported lib.weidian_export.
            res = we.publish_weidian_final_from_ledger(
                ledger,
                inbox=fake_prod,
                trigger="t-prod-reject",
                date_lo="2026-11-20",
                date_hi="2026-11-30",
            )
            self.assertFalse(res["published"])
            self.assertTrue(res.get("skipped"))
            self.assertEqual(res.get("error"), "production_inbox_gate")
            self.assertIn("date_hi_not_2026-12-31", res.get("gateReasons") or [])
            self.assertIn("nCells_88_not_336", res.get("gateReasons") or [])
            self.assertFalse((fake_prod / "current" / "READY").exists())
            self.assertFalse((fake_prod / "outbox" / "PENDING_DELIVERY").exists())
            self.assertFalse(any(fake_prod.glob("incoming/*/READY")))
            self.assertFalse((fake_prod / "outbox" / "latest_event.json").exists())
        finally:
            we.PRODUCTION_INBOX_ROOT = old
            we.PRODUCTION_DATE_LO, we.PRODUCTION_DATE_HI, we.PRODUCTION_NCELLS = old_lo, old_hi, old_n
            os.environ["HOSTEX_WEIDIAN_INBOX"] = str(self.inbox)

    def test_dry_run_does_not_write(self):
        ledger = _ledger(self.st / "strategy_ledger_v1.json", _fill_cells())
        res = publish_weidian_final_from_ledger(ledger, trigger="t-dry", dry_run=True)
        self.assertFalse(res["published"])
        self.assertTrue(res.get("wouldPublish"))
        self.assertTrue(res.get("dryRun"))
        self.assertEqual(res.get("nCells"), 336)
        self.assertFalse((self.inbox / "current").exists())
        self.assertFalse((self.inbox / "outbox" / "PENDING_DELIVERY").exists())


class TestHandoffStatus(unittest.TestCase):
    def test_handable_false_for_current_v41_production(self):
        if not (PROD_INBOX / "current" / "MANIFEST.json").is_file():
            self.skipTest("production weidian inbox not present")
        rep = evaluate_handoff_status(PROD_INBOX, ledger_path=PROD_LEDGER if PROD_LEDGER.is_file() else None)
        self.assertEqual(rep["currentBatchId"], VERIFIED_V41_BATCH_ID)
        self.assertEqual(rep["contentSha256"], VERIFIED_V41_CONTENT_SHA256)
        self.assertEqual(rep["dateRange"], ["2026-11-20", "2026-12-31"])
        self.assertEqual(rep["nCells"], 336)
        self.assertFalse(rep["hasJanuary"])
        self.assertTrue(rep["fenMatches"])
        self.assertTrue(rep["ackDeliveredVerified"])
        self.assertTrue(rep["isVerifiedV41"])
        self.assertIsNone(rep["pendingBatchId"])
        self.assertFalse(rep["handable"])
        self.assertIn("already_verified_v41_e7366f229085", rep["reasons"])
        self.assertIn("already_acked_delivered_verified", rep["reasons"])
        self.assertIn("no_pending", rep["reasons"])

    def test_handable_true_only_for_new_complete_pending(self):
        td = Path(tempfile.mkdtemp(prefix="weidian-handoff-"))
        try:
            st = td / "state"
            inbox = td / "inbox"
            st.mkdir()
            os.environ["HOSTEX_REPRICE_STATE"] = str(st)
            os.environ["HOSTEX_WEIDIAN_INBOX"] = str(inbox)
            ledger = _ledger(st / "strategy_ledger_v1.json", _fill_cells(), version=99)
            res = publish_weidian_final_from_ledger(ledger, trigger="t-handable")
            self.assertTrue(res["published"])
            self.assertNotEqual(res["contentSha256"], VERIFIED_V41_CONTENT_SHA256)
            rep = evaluate_handoff_status(inbox, ledger_path=ledger)
            self.assertTrue(rep["handable"], rep)
            self.assertEqual(rep["nCells"], 336)
            self.assertFalse(rep["hasJanuary"])
            self.assertTrue(rep["fenMatches"])
            self.assertFalse(rep["ackDeliveredVerified"])
            self.assertFalse(rep["isVerifiedV41"])
            self.assertEqual(rep["pendingBatchId"], res["batchId"])
        finally:
            os.environ.pop("HOSTEX_WEIDIAN_INBOX", None)
            os.environ.pop("HOSTEX_REPRICE_STATE", None)
            shutil.rmtree(td, ignore_errors=True)

    def test_handable_false_if_v41_pending_reappears(self):
        td = Path(tempfile.mkdtemp(prefix="weidian-handoff-v41-"))
        try:
            cur = td / "current"
            cur.mkdir(parents=True)
            (td / "outbox" / "acks").mkdir(parents=True)
            manifest = {
                "batchId": VERIFIED_V41_BATCH_ID,
                "dateRange": ["2026-11-20", "2026-12-31"],
                "nCells": 336,
                "contentSha256": VERIFIED_V41_CONTENT_SHA256,
                "sourceLedgerVersion": 41,
                "sourceLedgerSha256": "c35943a416b64e830503be289f889d40752fa494ed936bacfc7765a319258186",
            }
            (cur / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
            # Minimal 336-row CSV with fen = round(300/2)*100
            lines = ["stay_date,roomTypeId,room_type,P_strategy_yuan,priceFen"]
            d0 = date(2026, 11, 20)
            ids = [1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008]
            for i in range(42):
                ds = (d0 + timedelta(days=i)).isoformat()
                for rid, name in zip(ids, ROOMS):
                    lines.append(f"{ds},{rid},{name},300,15000")
            (cur / "P_strategy_vs_priceFen.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
            (cur / "weidian_final_price_batch.json").write_text("{}\n", encoding="utf-8")
            (td / "outbox" / "PENDING_DELIVERY").write_text(VERIFIED_V41_BATCH_ID + "\n")
            ack = {
                "sourceBatchId": VERIFIED_V41_BATCH_ID,
                "batchId": VERIFIED_V41_BATCH_ID,
                "contentSha256": VERIFIED_V41_CONTENT_SHA256,
                "status": "delivered_verified",
                "readbackMatched": True,
            }
            (td / "outbox" / "acks" / f"{VERIFIED_V41_BATCH_ID}.json").write_text(json.dumps(ack), encoding="utf-8")
            rep = evaluate_handoff_status(td)
            self.assertFalse(rep["handable"], rep)
            self.assertTrue(rep["isVerifiedV41"])
            self.assertTrue(rep["ackDeliveredVerified"])
            self.assertEqual(rep["pendingBatchId"], VERIFIED_V41_BATCH_ID)
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
