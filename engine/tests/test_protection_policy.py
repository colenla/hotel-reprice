#!/usr/bin/env python3
"""Execution-caliber protection: protect computed prices, do not freeze later judgment."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.apply_rules import morning_final_P
from lib.protection import (
    ProtectionStore,
    gate_on_order_cell,
    override_matches_cell,
    protection_until_for_stay_night,
    should_notify_on_order,
    validate_manual_override,
)


class TestOnOrderWriteGate(unittest.TestCase):
    def test_repeat_status_or_time_update_does_not_raise(self):
        for kind in ("status_change", "updated", "unknown"):
            g = gate_on_order_cell(
                kind=kind, P_proposed=340, P_current=300,
                protected=True, stay_date="2026-11-20", today="2026-11-20",
            )
            self.assertFalse(g["allow_write"], kind)
            self.assertEqual(g["reason"], "immaterial_same_order_update")
            self.assertFalse(g["notify"])
            self.assertFalse(should_notify_on_order(kind))

    def test_new_order_can_raise_under_protection(self):
        g = gate_on_order_cell(
            kind="new", P_proposed=320, P_current=290,
            protected=True, stay_date="2026-11-20", today="2026-11-20",
        )
        self.assertTrue(g["allow_write"])
        self.assertEqual(g["reason"], "protected_recompute_uplift_or_hold_allowed")
        self.assertTrue(g["notify"])
        self.assertTrue(should_notify_on_order("new"))

    def test_date_change_can_raise_under_protection(self):
        g = gate_on_order_cell(
            kind="date_change", P_proposed=320, P_current=300,
            protected=True, stay_date="2026-11-21", today="2026-11-20",
        )
        self.assertTrue(g["allow_write"])

    def test_inventory_decrease_can_raise_under_protection(self):
        g = gate_on_order_cell(
            kind="inventory_decrease", P_proposed=320, P_current=300,
            protected=True, stay_date="2026-11-20", today="2026-11-20",
        )
        self.assertTrue(g["allow_write"])

    def test_cancel_does_not_discount(self):
        g = gate_on_order_cell(
            kind="cancelled", P_proposed=250, P_current=320,
            protected=True, stay_date="2026-11-20", today="2026-11-20",
        )
        self.assertFalse(g["allow_write"])
        self.assertEqual(g["reason"], "cancel_does_not_auto_discount")
        self.assertTrue(should_notify_on_order("cancelled"))

    def test_protection_blocks_automatic_rollback(self):
        g = gate_on_order_cell(
            kind="new", P_proposed=260, P_current=320,
            protected=True, stay_date="2026-11-22", today="2026-11-20",
        )
        self.assertFalse(g["allow_write"])
        self.assertEqual(g["reason"], "protection_blocks_automatic_rollback")

    def test_same_day_no_markdown_even_unprotected(self):
        g = gate_on_order_cell(
            kind="new", P_proposed=260, P_current=320,
            protected=False, stay_date="2026-11-20", today="2026-11-20",
        )
        self.assertFalse(g["allow_write"])
        self.assertEqual(g["reason"], "same_day_no_markdown")

    def test_future_unprotected_discount_still_allowed(self):
        g = gate_on_order_cell(
            kind="new", P_proposed=260, P_current=320,
            protected=False, stay_date="2026-11-25", today="2026-11-20",
        )
        self.assertTrue(g["allow_write"])
        self.assertEqual(g["reason"], "on_order_recompute_allowed")

    def test_user_override_can_change_specified_cell(self):
        g = gate_on_order_cell(
            kind="status_change", P_proposed=320, P_current=290,
            protected=True, stay_date="2026-11-20", today="2026-11-20",
            user_override_match=True,
        )
        self.assertTrue(g["allow_write"])
        self.assertEqual(g["reason"], "user_authorized_protection_override")


class TestManualOverrideAuthorization(unittest.TestCase):
    def _art(self, override, trigger="manual_review"):
        return {"trigger": trigger, "user_authorized_protection_override": override}

    def test_no_authorization_cannot_change_protected_cell(self):
        with self.assertRaisesRegex(RuntimeError, "explicit CLI opt-in"):
            validate_manual_override(self._art({
                "authorization_source": "t89u",
                "stay_date": "2026-11-20",
                "room_type": "商务双床",
                "P_before": 290,
                "P_after": 320,
            }), authorization_source=None)

    def test_authorized_specified_cell_matches(self):
        ov = validate_manual_override(self._art({
            "authorization_source": "t89u",
            "stay_date": "2026-11-20",
            "room_type": "商务双床",
            "P_before": 290,
            "P_after": 320,
        }), authorization_source="t89u")
        self.assertEqual(ov["authorization_source"], "t89u")
        self.assertTrue(override_matches_cell(ov, "2026-11-20", "商务双床", 290, 320))
        self.assertFalse(override_matches_cell(ov, "2026-11-20", "商务大床", 300, 320))
        self.assertFalse(override_matches_cell(ov, "2026-11-20", "商务双床", 290, 340))

    def test_legacy_t86u_flat_shape_still_accepted(self):
        ov = validate_manual_override(self._art({
            "authorization_source": "t86u",
            "stay_date": "2026-11-20",
            "room_type": "商务双床",
            "P_before": 290,
            "P_after": 320,
        }), authorization_source="t86u")
        self.assertTrue(override_matches_cell(ov, "2026-11-20", "商务双床", 290, 320))

    def test_source_mismatch_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            validate_manual_override(self._art({
                "authorization_source": "t86u",
                "stay_date": "2026-11-20",
                "room_type": "商务双床",
                "P_before": 290,
                "P_after": 320,
            }), authorization_source="t89u")

    def test_does_not_become_open_grid(self):
        ov = validate_manual_override(self._art({
            "authorization_source": "t89u",
            "cells": [
                {"stay_date": "2026-11-20", "room_type": "商务双床", "P_before": 290, "P_after": 320},
            ],
        }), authorization_source="t89u")
        self.assertEqual(len(ov["cells"]), 1)
        self.assertFalse(override_matches_cell(ov, "2026-11-20", "豪华单人", 300, 320))

    def test_no_flag_and_no_payload_is_ok(self):
        self.assertIsNone(validate_manual_override({"trigger": "manual_review"}, authorization_source=None))


class TestMorningTakeHigherUnchanged(unittest.TestCase):
    def test_take_higher_only_when_inventory_decreased(self):
        a = morning_final_P(P_llm=300, P_current=320, available_before=3, available_now=2)
        self.assertEqual(a["P_final"], 320)
        self.assertTrue(a["take_higher_applied"])
        b = morning_final_P(P_llm=300, P_current=320, available_before=3, available_now=3)
        self.assertEqual(b["P_final"], 300)
        self.assertFalse(b["take_higher_applied"])
        c = morning_final_P(P_llm=300, P_current=320, available_before=None, available_now=2)
        self.assertEqual(c["P_final"], 300)
        self.assertFalse(c["take_higher_applied"])


if __name__ == "__main__":
    unittest.main()


class TestStayNightProtectionUntil(unittest.TestCase):
    def test_single_night_is_next_morning(self):
        # booked 11/28 for stay 11/28 → until 11/29 08:00
        until = protection_until_for_stay_night("2026-11-28")
        self.assertEqual(until.isoformat(), "2026-11-29T08:00:00+08:00")

    def test_multi_night_each_cell_uses_that_night_next_morning(self):
        # Ctrip 豪华单人 11/27–11/29: 11/27 → 11/28 08:00; 11/28 → 11/29 08:00
        import tempfile
        from datetime import datetime, timezone, timedelta
        SH = timezone(timedelta(hours=8))
        with tempfile.TemporaryDirectory() as td:
            store = ProtectionStore(Path(td) / "windows.json")
            # order placed 11/27 08:18 must not pin every night to 11/28 08:00
            marked = store.mark_on_order(
                ["2026-11-27", "2026-11-28"],
                "豪华单人",
                event_id="test-multi-night",
                event_at=datetime(2026, 11, 27, 8, 18, tzinfo=SH),
                dry_run=False,
            )
            by = {m["stay_date"]: m["until"] for m in marked}
            self.assertEqual(by["2026-11-27"], "2026-11-28T08:00:00+08:00")
            self.assertEqual(by["2026-11-28"], "2026-11-29T08:00:00+08:00")
            reloaded = ProtectionStore(Path(td) / "windows.json").load()
            self.assertEqual(
                reloaded.active("2026-11-28", "豪华单人", datetime(2026, 11, 28, 12, 0, tzinfo=SH))["until"],
                "2026-11-29T08:00:00+08:00",
            )


