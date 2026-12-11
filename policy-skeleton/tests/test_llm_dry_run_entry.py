#!/usr/bin/env python3
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin" / "llm_decision_dry_run.py"
MORNING = ROOT / "bin" / "morning_restore_skeleton.py"
sys.path.insert(0, str(ROOT))
from skeleton.master_policy import MASTER_POLICY_VERSION
from skeleton.llm_artifact import validate_llm_decision_artifact


class TestLlmDryRun(unittest.TestCase):
    def test_input_only_dry_run(self):
        r = subprocess.run([sys.executable, str(BIN), "--trigger", "on_order"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        data = json.loads(r.stdout)
        self.assertEqual(data["mode"], "dry_run_input_only")
        self.assertFalse(data["write_attempted"])

    def test_reject_bad_policy_version(self):
        art = {
            "decision_id": "x",
            "created_at": "t",
            "master_policy_version": "wrong",
            "trigger": "on_order",
            "cells": [{"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 400, "channel_plan": {}}],
            "constraints_ack": {"morning_restore": True, "future_discount": True, "on_order_protection": True},
            "write_allowed": False,
        }
        vr = validate_llm_decision_artifact(art)
        self.assertFalse(vr.ok)
        self.assertIn("master_policy_version_mismatch", vr.errors)

    def test_write_allowed_blocked_by_unauthorized_params(self):
        art = {
            "decision_id": "x",
            "created_at": "t",
            "master_policy_version": MASTER_POLICY_VERSION,
            "trigger": "on_order",
            "cells": [{"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 400}],
            "constraints_ack": {"morning_restore": True, "future_discount": True, "on_order_protection": True},
            "unauthorized_params": ["on_order_protection_duration"],
            "write_allowed": True,
        }
        vr = validate_llm_decision_artifact(art)
        self.assertFalse(vr.ok)
        self.assertIn("write_allowed_true_but_unauthorized_params_present", vr.errors)

    def test_validate_fixture_via_cli(self):
        art = {
            "decision_id": "dry1",
            "created_at": "2026-11-19T14:00:00+08:00",
            "master_policy_version": MASTER_POLICY_VERSION,
            "trigger": "manual_review",
            "cells": [{"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 370, "reason": "hold"}],
            "constraints_ack": {"morning_restore": True, "future_discount": True, "on_order_protection": True},
            "write_allowed": False,
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            path = f.name
        r = subprocess.run([sys.executable, str(BIN), "--artifact-json", path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"])
        self.assertFalse(out["write_attempted"])

    def test_morning_skeleton_pending_clock(self):
        r = subprocess.run([sys.executable, str(MORNING)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        data = json.loads(r.stdout)
        self.assertEqual(data["clock_status"], "PENDING_USER_APPROVAL")
        self.assertEqual(data["routine"], "NOT_CREATED")
        self.assertFalse(data["write_attempted"])


if __name__ == "__main__":
    unittest.main()
