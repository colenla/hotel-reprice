#!/usr/bin/env python3
"""Morning window caliber (t228u/t229u): restore today, markdown next 2–3 days."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.apply_rules import (
    morning_future_decision,
    morning_today_decision,
    morning_window_dates,
    plan_morning_window,
)
from lib.constants import MORNING_FUTURE_DAYS


class TestMorningWindowDates(unittest.TestCase):
    def test_default_is_today_plus_3(self):
        self.assertEqual(MORNING_FUTURE_DAYS, 3)
        self.assertEqual(
            morning_window_dates("2026-11-29"),
            ["2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"],
        )

    def test_future_days_2(self):
        self.assertEqual(
            morning_window_dates("2026-11-29", 2),
            ["2026-11-29", "2026-11-30", "2026-12-01"],
        )

    def test_rejects_out_of_range(self):
        with self.assertRaises(ValueError):
            morning_window_dates("2026-11-29", 4)
        with self.assertRaises(ValueError):
            morning_window_dates("2026-11-29", 1)


class TestTodayRestoreAndHold(unittest.TestCase):
    def test_today_below_base_restores(self):
        r = morning_today_decision(P_current=400, P_base=440)
        self.assertTrue(r["ok"])
        self.assertEqual(r["P_final"], 440)
        self.assertTrue(r["would_write"])
        self.assertEqual(r["reason"], "today_restore_to_monthly_base")
        self.assertEqual(r["T_today"], 440)

    def test_today_already_above_base_must_not_markdown(self):
        r = morning_today_decision(P_current=440, P_base=370, P_llm=350)
        self.assertEqual(r["P_final"], 440)
        self.assertFalse(r["would_write"])
        self.assertEqual(r["reason"], "today_hold_already_above_base")
        self.assertEqual(r["T_today"], 440)

    def test_today_at_base_holds(self):
        r = morning_today_decision(P_current=300, P_base=300)
        self.assertEqual(r["P_final"], 300)
        self.assertFalse(r["would_write"])
        self.assertEqual(r["reason"], "today_hold_already_at_base")

    def test_today_restore_below_min_step_skips_write(self):
        r = morning_today_decision(P_current=240, P_base=250)
        self.assertEqual(r["P_final"], 240)
        self.assertFalse(r["would_write"])
        self.assertEqual(r["reason"], "today_restore_below_min_step")
        self.assertEqual(r["T_today"], 250)

    def test_inventory_llm_uplift_only_when_leftover_down(self):
        up = morning_today_decision(
            P_current=440, P_base=370, P_llm=480,
            available_before=3, available_now=2,
        )
        self.assertEqual(up["P_final"], 480)
        self.assertTrue(up["would_write"])
        self.assertTrue(up["take_higher_applied"])
        self.assertEqual(up["reason"], "inventory_decreased_llm_uplift")

        no = morning_today_decision(
            P_current=440, P_base=370, P_llm=480,
            available_before=3, available_now=3,
        )
        self.assertEqual(no["P_final"], 440)
        self.assertFalse(no["would_write"])
        self.assertFalse(no["take_higher_applied"])

    def test_inventory_decrease_does_not_allow_today_markdown(self):
        r = morning_today_decision(
            P_current=440, P_base=370, P_llm=350,
            available_before=3, available_now=1,
        )
        self.assertEqual(r["P_final"], 440)
        self.assertFalse(r["would_write"])
        self.assertTrue(r["take_higher_applied"])


class TestFutureWindowMarkdown(unittest.TestCase):
    def test_three_day_descending_stair_when_current_and_base_high_enough(self):
        # Current and base both 440: funnel = floor = 420/400/380, a real stair.
        d1 = morning_future_decision(k=1, T_today=440, P_current=440, P_base=440, P_hist=460)
        d2 = morning_future_decision(k=2, T_today=440, P_current=440, P_base=440, P_hist=500)
        d3 = morning_future_decision(k=3, T_today=440, P_current=440, P_base=440, P_hist=460)
        self.assertEqual([d1["P_final"], d2["P_final"], d3["P_final"]], [420, 400, 380])
        self.assertTrue(d1["would_write"] and d2["would_write"] and d3["would_write"])
        self.assertLess(d2["P_final"], d1["P_final"])
        self.assertLess(d3["P_final"], d2["P_final"])
        self.assertNotEqual(d1["P_final"], d2["P_final"])
        self.assertNotEqual(d2["P_final"], d3["P_final"])

    def test_farther_days_cheaper_when_today_is_above_base(self):
        d1 = morning_future_decision(k=1, T_today=500, P_current=500, P_base=440, P_hist=460)
        d2 = morning_future_decision(k=2, T_today=500, P_current=500, P_base=440, P_hist=460)
        d3 = morning_future_decision(k=3, T_today=500, P_current=500, P_base=440, P_hist=460)
        # funnel 480/460/440; floor 420/400/380 → 480, 460, 440
        self.assertEqual([d1["P_final"], d2["P_final"], d3["P_final"]], [480, 460, 440])
        self.assertTrue(d1["would_write"] and d2["would_write"] and d3["would_write"])
        self.assertLess(d2["P_final"], d1["P_final"])
        self.assertLess(d3["P_final"], d2["P_final"])

    def test_already_cheaper_future_is_not_raised(self):
        r = morning_future_decision(k=1, T_today=270, P_current=240, P_base=250, P_hist=266)
        self.assertEqual(r["P_final"], 240)
        self.assertFalse(r["would_write"])
        self.assertEqual(r["reason"], "future_hold_already_le_volume_target")

    def test_min_step_skip(self):
        # current 295 vs today 300 is not yet a full step; target 280 is 15 below.
        r = morning_future_decision(k=1, T_today=300, P_current=295, P_base=300)
        self.assertFalse(r["would_write"])
        self.assertEqual(r["P_final"], 295)
        self.assertEqual(r["reason"], "future_markdown_below_min_step")

    def test_already_cheaper_than_today_is_not_cut_further(self):
        # 电竞单人-like: 240 is already 30 below today 270; k=3 target 210 must not write.
        r = morning_future_decision(k=3, T_today=270, P_current=240, P_base=250, P_hist=266)
        self.assertEqual(r["P_final"], 240)
        self.assertFalse(r["would_write"])
        self.assertEqual(r["reason"], "future_hold_already_cheaper_than_today")


class TestPlanDoesNotTouchBeyondWindow(unittest.TestCase):
    def test_only_window_dates_in_results(self):
        cells = {}
        for ds, p, b in (
            ("2026-11-29", 440, 370),
            ("2026-11-30", 440, 370),
            ("2026-12-01", 440, 440),
            ("2026-12-02", 440, 440),
            ("2026-12-03", 440, 440),  # out of default 3-day window
            ("2026-12-15", 440, 440),
        ):
            cells[f"{ds}|电竞大床"] = {
                "stay_date": ds, "room_type": "电竞大床",
                "P_strategy": p, "P_monthly_or_temp_base": b,
            }

        def get_cell(ds, rt):
            return cells.get(f"{ds}|{rt}")

        plan = plan_morning_window(
            as_of="2026-11-29",
            get_cell=get_cell,
            room_types=["电竞大床"],
            future_days=3,
        )
        dates = {r["stay_date"] for r in plan["results"]}
        self.assertEqual(dates, {"2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"})
        self.assertNotIn("2026-12-03", dates)
        self.assertNotIn("2026-12-15", dates)
        today = next(r for r in plan["results"] if r["stay_date"] == "2026-11-29")
        self.assertFalse(today["would_write"])
        self.assertEqual(today["P_suggested"], 440)
        self.assertEqual(today["reason"], "today_hold_already_above_base")
        d1 = next(r for r in plan["results"] if r["stay_date"] == "2026-11-30")
        d2 = next(r for r in plan["results"] if r["stay_date"] == "2026-12-01")
        d3 = next(r for r in plan["results"] if r["stay_date"] == "2026-12-02")
        self.assertEqual([d1["P_suggested"], d2["P_suggested"], d3["P_suggested"]], [420, 400, 380])
        self.assertTrue(d1["would_write"] and d2["would_write"] and d3["would_write"])
        self.assertLess(d1["P_suggested"], today["P_suggested"])
        self.assertLess(d2["P_suggested"], d1["P_suggested"])
        self.assertLess(d3["P_suggested"], d2["P_suggested"])

    def test_below_base_restore_in_plan(self):
        cells = {
            "2026-11-29|豪华单人": {
                "stay_date": "2026-11-29", "room_type": "豪华单人",
                "P_strategy": 260, "P_monthly_or_temp_base": 290,
            },
            "2026-11-30|豪华单人": {
                "stay_date": "2026-11-30", "room_type": "豪华单人",
                "P_strategy": 290, "P_monthly_or_temp_base": 290,
            },
            "2026-12-01|豪华单人": {
                "stay_date": "2026-12-01", "room_type": "豪华单人",
                "P_strategy": 290, "P_monthly_or_temp_base": 290,
            },
        }

        def get_cell(ds, rt):
            return cells.get(f"{ds}|{rt}")

        plan = plan_morning_window(
            as_of="2026-11-29",
            get_cell=get_cell,
            room_types=["豪华单人"],
            future_days=2,
        )
        today = next(r for r in plan["results"] if r["stay_date"] == "2026-11-29")
        self.assertTrue(today["would_write"])
        self.assertEqual(today["P_suggested"], 290)
        self.assertEqual(today["reason"], "today_restore_to_monthly_base")
        # window of 2 future days does not include 12/02
        dates = {r["stay_date"] for r in plan["results"]}
        self.assertEqual(dates, {"2026-11-29", "2026-11-30", "2026-12-01"})


if __name__ == "__main__":
    unittest.main()
