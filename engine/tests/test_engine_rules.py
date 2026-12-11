#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DESIGN = Path(os.environ.get("HOSTEX_POLICY_SKELETON", str(Path(__file__).resolve().parents[2] / "policy-skeleton")))
sys.path.insert(0, str(DESIGN))

from lib.apply_rules import (
    cancel_auto_discount_forbidden,
    formula_fill_forbidden,
    in_write_window,
    inventory_decreased,
    morning_final_P,
)
from lib.channels import channel_price, plan_for_P
from lib.constants import MASTER_POLICY_VERSION
from lib.protection import is_protected, protection_until_for_event
from skeleton.nights import expand_nights
from skeleton.llm_artifact import validate_llm_decision_artifact


SH = timezone(timedelta(hours=8))
BIN = ROOT / "bin"


def _cli_env():
    td = Path(tempfile.mkdtemp(prefix="engine-test-"))
    mon, st, logs = td / "monitor", td / "state", td / "logs"
    mon.mkdir(); st.mkdir(); logs.mkdir()
    cells = {
        "2026-11-22|电竞大床": {
            "stay_date": "2026-11-22", "room_type": "电竞大床",
            "P_strategy": 350, "P_monthly_or_temp_base": 350,
        }
    }
    (st / "strategy_ledger_v1.json").write_text(json.dumps({"version": 1, "cells": cells, "history": []}))
    (st / "protection_windows.json").write_text(json.dumps({"windows": {}}))
    env = os.environ.copy()
    env["HOSTEX_REPRICE_STATE"] = str(st)
    env["HOSTEX_REPRICE_LOGS"] = str(logs)
    env["HOSTEX_MONITOR_STATE"] = str(mon)
    env["HOSTEX_WECHAT_HOOK"] = "0"
    return env




class TestWindowAndChannels(unittest.TestCase):
    def test_window(self):
        self.assertTrue(in_write_window("2026-11-22"))
        self.assertTrue(in_write_window("2026-11-30"))
        self.assertTrue(in_write_window("2026-11-21"))
        self.assertTrue(in_write_window("2026-12-01"))

    def test_half_price(self):
        self.assertEqual(channel_price(370, "tiktok"), 185)
        self.assertEqual(channel_price(375, "tiktok"), 188)  # round half
        self.assertEqual(plan_for_P(370)["meituan_hotel"], 370)
        self.assertEqual(plan_for_P(370)["ctrip"], 370)
        self.assertEqual(plan_for_P(370)["tiktok"], 185)


class TestProtectionExpiry(unittest.TestCase):
    def test_until_next_day_0800(self):
        ev = datetime(2026, 11, 22, 15, 30, tzinfo=SH)
        until = protection_until_for_event(ev)
        self.assertEqual(until.isoformat(), "2026-11-23T08:00:00+08:00")
        self.assertTrue(is_protected(until.isoformat(), datetime(2026, 11, 23, 7, 59, tzinfo=SH)))
        self.assertFalse(is_protected(until.isoformat(), datetime(2026, 11, 23, 8, 0, tzinfo=SH)))


class TestMorningTakeHigher(unittest.TestCase):
    def test_inv_decreased_take_higher(self):
        r = morning_final_P(P_llm=300, P_current=340, available_before=3, available_now=2)
        self.assertEqual(r["P_final"], 340)
        self.assertTrue(r["take_higher_applied"])
        self.assertEqual(r["reason"], "inventory_decreased_take_higher")

    def test_inv_not_decreased_no_take_higher(self):
        r = morning_final_P(P_llm=300, P_current=340, available_before=3, available_now=3)
        self.assertEqual(r["P_final"], 300)
        self.assertFalse(r["take_higher_applied"])
        self.assertEqual(r["reason"], "history_llm_recompute")

    def test_inv_decreased_but_llm_already_higher(self):
        r = morning_final_P(P_llm=360, P_current=340, available_before=3, available_now=1)
        self.assertEqual(r["P_final"], 360)
        self.assertFalse(r["take_higher_applied"])

    def test_missing_llm_refuse(self):
        r = morning_final_P(P_llm=None, P_current=340, available_before=3, available_now=1)
        self.assertFalse(r["ok"])
        self.assertIsNone(r["P_final"])

    def test_inventory_decreased_helper(self):
        self.assertTrue(inventory_decreased(4, 2))
        self.assertFalse(inventory_decreased(2, 2))
        self.assertFalse(inventory_decreased(None, 1))


class TestNightsAndCancel(unittest.TestCase):
    def test_multinight(self):
        self.assertEqual(expand_nights("2026-11-22", "2026-11-25"),
                         ["2026-11-22", "2026-11-23", "2026-11-24"])

    def test_date_change_union(self):
        a = set(expand_nights("2026-11-22", "2026-11-24"))
        b = set(expand_nights("2026-11-23", "2026-11-26"))
        self.assertEqual(sorted(a | b),
                         ["2026-11-22", "2026-11-23", "2026-11-24", "2026-11-25"])

    def test_cancel_no_discount(self):
        self.assertIn("cancel_does_not_auto_discount", cancel_auto_discount_forbidden())


class TestNoFormulaAndArtifact(unittest.TestCase):
    def test_formula_forbidden_string(self):
        self.assertIn("FORBIDDEN", formula_fill_forbidden())

    def test_missing_proposed_blocks(self):
        art = {
            "decision_id": "t",
            "created_at": "x",
            "master_policy_version": MASTER_POLICY_VERSION,
            "trigger": "morning_restore",
            "cells": [{"room_type": "电竞大床", "stay_date": "2026-11-22"}],
            "constraints_ack": {"morning_restore": True, "future_discount": True, "on_order_protection": True},
            "write_allowed": True,
        }
        vr = validate_llm_decision_artifact(art, authorized_date_lo="2026-11-22", authorized_date_hi="2026-11-30")
        self.assertFalse(vr.ok)
        self.assertTrue(any("cell_missing:P_proposed" in e for e in vr.errors))

    def test_outside_window_blocked(self):
        art = {
            "decision_id": "t",
            "created_at": "x",
            "master_policy_version": MASTER_POLICY_VERSION,
            "trigger": "on_order",
            "cells": [{"room_type": "电竞大床", "stay_date": "2026-12-05", "P_proposed": 400}],
            "constraints_ack": {"morning_restore": True, "future_discount": True, "on_order_protection": True},
            "write_allowed": True,
        }
        vr = validate_llm_decision_artifact(art, authorized_date_lo="2026-11-22", authorized_date_hi="2026-11-30")
        self.assertFalse(vr.ok)
        self.assertTrue(any("date_after_auth_window" in e for e in vr.errors))


class TestCliDryRun(unittest.TestCase):
    def test_morning_without_artifact_holds(self):
        r = subprocess.run(
            [sys.executable, str(BIN / "morning_recompute.py"), "--as-of", "2026-11-22"],
            capture_output=True, text=True, env=_cli_env(),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["mode"], "morning_recompute_dry_run")
        self.assertFalse(data["channel_post"])
        self.assertEqual(data.get("future_days"), 3)
        today = [x for x in data["results"] if x["stay_date"] == "2026-11-22" and x["room_type"] == "电竞大床"][0]
        self.assertEqual(today["P_suggested"], 350)
        self.assertFalse(today["would_write"])
        # Fixture ledger has no cells after 11/22, so future window rows have no suggestion.
        self.assertTrue(any(x.get("P_suggested") is None and x["stay_date"] > "2026-11-22" for x in data["results"]))
        self.assertTrue(all(x["stay_date"] <= "2026-11-25" for x in data["results"]))

    def test_morning_take_higher_with_fixture(self):
        art = {
            "decision_id": "fix1",
            "created_at": "2026-11-23T08:00:00+08:00",
            "master_policy_version": MASTER_POLICY_VERSION,
            "trigger": "morning_restore",
            "model_id": "fixture",
            "cells": [
                {"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 300, "P_monthly_anchor": 370},
            ],
            "constraints_ack": {"morning_restore": True, "future_discount": True, "on_order_protection": True},
            "write_allowed": False,
        }
        # Note: morning_restore validator requires P_proposed==P_monthly_anchor when both present
        # For history recompute path we use trigger that allows recompute — use manual_review for fixture math
        art["trigger"] = "manual_review"
        del art["cells"][0]["P_monthly_anchor"]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            ap = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"电竞大床": 3}, f)
            before = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"电竞大床": 1}, f)
            now = f.name
        r = subprocess.run(
            [
                sys.executable, str(BIN / "morning_recompute.py"),
                "--as-of", "2026-11-22",
                "--artifact-json", ap,
                "--inventory-before-json", before,
                "--inventory-now-json", now,
            ],
            capture_output=True, text=True, env=_cli_env(),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        bed = [x for x in data["results"] if x["room_type"] == "电竞大床"][0]
        # strategy current (may be 350 after 15:22 write); llm 300; inv decreased → take higher
        self.assertIsNotNone(bed.get("P_suggested"))
        self.assertGreaterEqual(bed["P_suggested"], 300)
        self.assertTrue(bed["take_higher_applied"])
        self.assertFalse(bed["would_write_channels"])

    def test_on_order_cancel(self):
        ev = {
            "kind": "cancelled",
            "room_type": "电竞大床",
            "check_in": "2026-11-22",
            "check_out": "2026-11-24",
            "event_id": "t",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            path = f.name
        r = subprocess.run(
            [sys.executable, str(BIN / "on_order_decide.py"), "--event-json", path],
            capture_output=True, text=True, env=_cli_env(),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertIn("cancel_does_not_auto_discount", data["action"])
        self.assertFalse(data["would_write"])

    def test_on_order_date_change_union_no_artifact(self):
        ev = {
            "kind": "date_change",
            "room_type": "电竞大床",
            "check_in_before": "2026-11-22",
            "check_out_before": "2026-11-24",
            "check_in": "2026-11-23",
            "check_out": "2026-11-26",
            "event_id": "t2",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            path = f.name
        r = subprocess.run(
            [sys.executable, str(BIN / "on_order_decide.py"), "--event-json", path],
            capture_output=True, text=True, env=_cli_env(),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["nights_eval"],
                         ["2026-11-22", "2026-11-23", "2026-11-24", "2026-11-25"])
        self.assertFalse(data["would_write"])

    def test_live_flag_rejected(self):
        r = subprocess.run(
            [sys.executable, str(BIN / "morning_recompute.py"), "--live", "--as-of", "2026-11-22"],
            capture_output=True, text=True, env=_cli_env(),
        )
        self.assertEqual(r.returncode, 5)


if __name__ == "__main__":
    unittest.main()
