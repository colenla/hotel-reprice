#!/usr/bin/env python3
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from skeleton.nights import expand_nights, eval_nights_for_event
from skeleton.policy_types import StaySnapshot, ApprovedTargetCell, LiveChannelPrice
from skeleton.master_policy import MASTER_POLICY_VERSION, gate_ok
from skeleton.llm_artifact import validate_llm_decision_artifact
from skeleton.decide import reconcile_action, gate_channel_writes
from skeleton.conflict import (
    mechanical_repair_forbidden_under_master_policy,
    future_discount_vs_on_order,
)
from skeleton.holidays import classify_day, HolidayCalendarMeta
from skeleton.monthly_anchor_gen import build_candidate_month
from skeleton.policy_types import MonthlyAnchorCell, MonthlyAnchorGenerationMeta


def _art(**over):
    base = {
        "decision_id": "d1",
        "created_at": "2026-11-19 14:30:00 Asia/Shanghai",
        "master_policy_version": MASTER_POLICY_VERSION,
        "trigger": "on_order",
        "model_id": "llm-placeholder",
        "constraints_ack": {
            "morning_restore": True,
            "future_discount": True,
            "on_order_protection": True,
        },
        "on_order_protected_cells": [],
        "unauthorized_params": [],
        "write_allowed": True,
        "cells": [
            {
                "room_type": "电竞大床",
                "stay_date": "2026-11-25",
                "P_monthly_anchor": 370,
                "P_previous_target": 370,
                "P_proposed": 390,
                "rationale_short": "model",
            }
        ],
    }
    base.update(over)
    return base


class TestMasterPolicy(unittest.TestCase):
    def test_gate_version(self):
        self.assertTrue(gate_ok(MASTER_POLICY_VERSION))
        self.assertFalse(gate_ok("old"))

    def test_mechanical_repair_flag(self):
        self.assertIn("FORBIDDEN_UNDER_MASTER_POLICY", mechanical_repair_forbidden_under_master_policy())


class TestLLMArtifact(unittest.TestCase):
    def test_ok_artifact(self):
        r = validate_llm_decision_artifact(_art())
        self.assertTrue(r.ok)
        self.assertTrue(r.write_allowed)

    def test_script_does_not_invent_price_missing_proposed(self):
        a = _art()
        del a["cells"][0]["P_proposed"]
        r = validate_llm_decision_artifact(a)
        self.assertFalse(r.ok)

    def test_unauthorized_params_block_write(self):
        r = validate_llm_decision_artifact(
            _art(unauthorized_params=["amplitude_cap"], write_allowed=True)
        )
        self.assertFalse(r.write_allowed)
        self.assertFalse(r.ok)

    def test_morning_restore_must_match_anchor(self):
        r = validate_llm_decision_artifact(
            _art(
                trigger="morning_restore",
                cells=[{
                    "room_type": "电竞大床",
                    "stay_date": "2026-11-19",
                    "P_monthly_anchor": 370,
                    "P_previous_target": 400,
                    "P_proposed": 400,
                    "rationale_short": "wrong",
                }],
            )
        )
        self.assertFalse(r.ok)
        self.assertTrue(any("morning_restore_not_equal_anchor" in e for e in r.errors))

    def test_future_discount_cannot_hit_protected(self):
        r = validate_llm_decision_artifact(
            _art(
                trigger="future_discount_pass",
                on_order_protected_cells=[{"room_type": "电竞大床", "stay_date": "2026-11-25"}],
            )
        )
        self.assertFalse(r.ok)

    def test_date_window(self):
        r = validate_llm_decision_artifact(
            _art(), authorized_date_lo="2026-11-22", authorized_date_hi="2026-11-30"
        )
        # 11-25 inside — ok
        self.assertTrue(r.ok)
        r2 = validate_llm_decision_artifact(
            _art(), authorized_date_lo="2026-11-26", authorized_date_hi="2026-11-30"
        )
        self.assertFalse(r2.ok)


class TestReconcileReadonly(unittest.TestCase):
    def test_drift_vs_strategy(self):
        t = ApprovedTargetCell("2026-11-25", "电竞大床", 400, "s", None)
        live = LiveChannelPrice("2026-11-25", "电竞大床", 370)
        self.assertEqual(reconcile_action(target=t, live=live), "drift_from_strategy_target")


class TestNightsAndHoliday(unittest.TestCase):
    def test_union(self):
        fx = json.loads((ROOT / "fixtures/multi_night_modify.json").read_text())
        b = StaySnapshot(**fx["before"])
        a = StaySnapshot(**fx["after"])
        m = eval_nights_for_event([b], [a], "reservation_updated")
        self.assertEqual(sorted(m["电竞大床"]), fx["expect_nights_union"])

    def test_holiday_unavailable(self):
        meta = HolidayCalendarMeta("x", "missing", None, False)
        self.assertEqual(
            classify_day(
                iso_date="2026-10-01",
                meta=meta,
                official_holiday_dates=None,
                adjusted_workdays=None,
                adjusted_rest_days=None,
            )["class"],
            "unknown",
        )


class TestMonthStartCandidate(unittest.TestCase):
    def test_no_prod_write(self):
        meta = MonthlyAnchorGenerationMeta(
            month="2026-12",
            model_prompt_version="draft",
            listed_history_dataset_version="none",
            holiday_source="StateCouncil-pending",
            holiday_published_at=None,
            holiday_data_available=False,
            anchor_version="c",
            notes=(),
        )
        pack = build_candidate_month(
            meta=meta,
            cells=[MonthlyAnchorCell("2026-12-01", "电竞大床", 0, "c", confidence="low", missing_listed_history=True)],
        )
        self.assertFalse(pack["production_write"])


class TestOnOrderProtectionHelper(unittest.TestCase):
    def test_block(self):
        self.assertIsNotNone(future_discount_vs_on_order(True, True))


if __name__ == "__main__":
    unittest.main()
