#!/usr/bin/env python3
import json
import sys
import unittest
from unittest import skipUnless
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESIGN = Path(__import__("os").environ.get("HOSTEX_POLICY_SKELETON", str(Path(__file__).resolve().parents[2] / "policy-skeleton")))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(DESIGN))
from lib.apply_rules import formula_fill_forbidden, in_write_window, morning_final_P
from lib.llm_gate import validate
from skeleton.master_policy import MASTER_POLICY_VERSION

ART = ROOT / "logs/llm_propose_20261119/llm_decision_artifact.json"
DELIVER = Path("/workspace/deliverables/keyi-llm-proposed-prices-2230-20261119")


@skipUnless((__import__('pathlib').Path(__file__).resolve().parents[1] / 'logs' / 'llm_propose_20261119' / 'llm_decision_artifact.json').is_file(), 'offline package omits live llm_propose artifact')
class TestLlmPropose(unittest.TestCase):
    def test_artifact_validates(self):
        art = json.loads(ART.read_text())
        self.assertEqual(art["master_policy_version"], MASTER_POLICY_VERSION)
        self.assertFalse(art["write_allowed"])
        vr = validate(art)
        self.assertTrue(vr.ok, vr.errors)
        self.assertEqual(len(art["cells"]), 72)
        for c in art["cells"]:
            self.assertIn("P_proposed", c)
            self.assertTrue(in_write_window(c["stay_date"]))

    def test_no_outside_window_cells(self):
        art = json.loads(ART.read_text())
        for c in art["cells"]:
            self.assertTrue("2026-11-22" <= c["stay_date"] <= "2026-11-30")

    def test_formula_forbidden_string_still(self):
        self.assertIn("FORBIDDEN", formula_fill_forbidden())

    def test_take_higher_rule(self):
        r = morning_final_P(P_llm=190, P_current=210, available_before=4, available_now=3)
        self.assertEqual(r["P_final"], 210)
        self.assertTrue(r["take_higher_applied"])

    def test_deliverable_has_hold_on_dianjing_single_29(self):
        import csv
        rows = list(csv.DictReader(open(DELIVER / "01_cells.csv")))
        cell = next(r for r in rows if r["stay_date"] == "2026-11-29" and r["room_type"] == "电竞单人")
        self.assertEqual(cell["P_suggested"], "220")
        self.assertEqual(cell["take_higher_applied"], "True")
        self.assertEqual(cell["P_llm_raw"], "190")
        self.assertEqual(cell["change"], "持有")

    def test_missing_live_would_hold_logic(self):
        # structural: deliverable marks awaiting confirm; no channel post
        s = json.loads((DELIVER / "00_summary.json").read_text())
        self.assertFalse(s["channel_post"])
        self.assertTrue(s["awaiting_user_confirm_before_channel_write"])
        self.assertEqual(s["n_cells"], 72)


if __name__ == "__main__":
    unittest.main()
