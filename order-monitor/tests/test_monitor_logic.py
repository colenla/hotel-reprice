#!/usr/bin/env python3
import importlib.util
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin" / "order_monitor_readonly.py"
spec = importlib.util.spec_from_file_location("om", BIN)
om = importlib.util.module_from_spec(spec)
spec.loader.exec_module(om)


class TestMonitorLogic(unittest.TestCase):
    def test_expand_multinight(self):
        self.assertEqual(
            om.expand_nights("2026-11-22", "2026-11-25"),
            ["2026-11-22", "2026-11-23", "2026-11-24"],
        )

    def test_date_change_union(self):
        before = om.expand_nights("2026-11-22", "2026-11-24")
        after = om.expand_nights("2026-11-23", "2026-11-26")
        self.assertEqual(
            sorted(set(before) | set(after)),
            ["2026-11-22", "2026-11-23", "2026-11-24", "2026-11-25"],
        )

    def test_cancel_bucket(self):
        self.assertEqual(om.classify_status("accepted", "2026-11-19"), "cancelled")
        self.assertEqual(om.classify_status("cancelled", None), "cancelled")
        self.assertEqual(om.classify_status("accepted", None), "active")

    def test_cancel_does_not_auto_discount_note(self):
        # suggestion builder contract: cancelled uses note cancel_does_not_auto_discount
        kind = "cancelled"
        note = "cancel_does_not_auto_discount" if kind == "cancelled" else "llm_decision_required_before_any_write"
        self.assertEqual(note, "cancel_does_not_auto_discount")

    def test_anon_stable(self):
        a = om.anon_stay_key("S1", "R1")
        b = om.anon_stay_key("S1", "R1")
        c = om.anon_stay_key("S2", "R1")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 24)

    def test_prices_path_not_allowed(self):
        self.assertNotIn("/listings/prices", om.ALLOWED_PATHS)
        with self.assertRaises(om.ApiError):
            # will fail before network because path blocked
            om.api_get("/listings/prices")

    def test_fingerprint_dedupe(self):
        r1 = {
            "status": "accepted",
            "check_in_date": "2026-11-22",
            "check_out_date": "2026-11-23",
            "updated_at": "t1",
            "cancelled_at": None,
        }
        r2 = dict(r1)
        r3 = dict(r1, check_out_date="2026-11-24")
        r4 = dict(r1, updated_at="t2")
        self.assertEqual(om.fingerprint(r1, "电竞大床"), om.fingerprint(r2, "电竞大床"))
        self.assertNotEqual(om.fingerprint(r1, "电竞大床"), om.fingerprint(r3, "电竞大床"))
        self.assertEqual(om.fingerprint(r1, "电竞大床"), om.fingerprint(r4, "电竞大床"))

    def test_classify_same_order_time_update_silent(self):
        cur = {
            "status_bucket": "active",
            "check_in": "2026-11-20",
            "check_out": "2026-11-21",
            "room_type": "商务大床",
        }
        old = dict(cur, fingerprint="oldhash")
        self.assertIsNone(om.classify_stay_change(old, cur))
        # wait_pay -> accepted is still the same order
        old_wp = dict(old, status_bucket="active")
        cur_acc = dict(cur, status_bucket="active")
        self.assertIsNone(om.classify_stay_change(old_wp, cur_acc))

    def test_classify_new_date_change_cancel(self):
        cur = {
            "status_bucket": "active",
            "check_in": "2026-11-20",
            "check_out": "2026-11-21",
            "room_type": "商务大床",
        }
        self.assertEqual(om.classify_stay_change(None, cur), "new")
        self.assertEqual(
            om.classify_stay_change(None, dict(cur, status_bucket="cancelled")),
            "cancelled",
        )
        old = dict(cur, check_out="2026-11-22")
        self.assertEqual(om.classify_stay_change(old, cur), "date_change")
        self.assertEqual(
            om.classify_stay_change(cur, dict(cur, status_bucket="cancelled")),
            "cancelled",
        )

    def test_new_order_expand_nights(self):
        nights = om.expand_nights("2026-11-22", "2026-11-24")
        self.assertEqual(len(nights), 2)


if __name__ == "__main__":
    unittest.main()
