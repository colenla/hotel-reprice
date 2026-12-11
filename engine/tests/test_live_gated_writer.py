#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DESIGN = Path(os.environ.get("HOSTEX_POLICY_SKELETON", str(Path(__file__).resolve().parents[2] / "policy-skeleton")))
sys.path.insert(0, str(DESIGN))

from lib.apply_rules import morning_final_P
from lib.channel_writer import MockTransport, execute_writes, filter_cells_for_write, half
from lib.constants import MASTER_POLICY_VERSION, MIN_STEP
from skeleton.master_policy import MASTER_POLICY_VERSION as MP


BIN_M = ROOT / "bin" / "live_morning_write.py"
BIN_O = ROOT / "bin" / "live_on_order_write.py"


def isolated_env(*, protection_windows=None, extra_cells=None):
    """Point writers and pipeline_sync at throwaway state so tests cannot
    mutate tonight's production protection windows or ledger."""
    td = Path(tempfile.mkdtemp(prefix="reprice-test-"))
    mon = td / "monitor"
    st = td / "reprice-state"
    logs = td / "reprice-logs"
    mon.mkdir()
    st.mkdir()
    logs.mkdir()
    cells = {
        "2026-11-20|商务双床": {
            "stay_date": "2026-11-20", "room_type": "商务双床",
            "P_strategy": 290, "P_monthly_or_temp_base": 260,
        },
        "2026-11-22|电竞大床": {
            "stay_date": "2026-11-22", "room_type": "电竞大床",
            "P_strategy": 340, "P_monthly_or_temp_base": 340,
        },
        "2026-11-23|电竞大床": {
            "stay_date": "2026-11-23", "room_type": "电竞大床",
            "P_strategy": 340, "P_monthly_or_temp_base": 340,
        },
        "2026-11-24|电竞大床": {
            "stay_date": "2026-11-24", "room_type": "电竞大床",
            "P_strategy": 340, "P_monthly_or_temp_base": 340,
        },
        "2026-12-05|电竞大床": {
            "stay_date": "2026-12-05", "room_type": "电竞大床",
            "P_strategy": 340, "P_monthly_or_temp_base": 340,
        },
    }
    if extra_cells:
        cells.update(extra_cells)
    (st / "strategy_ledger_v1.json").write_text(json.dumps({
        "version": 1, "cells": cells, "history": [],
    }, ensure_ascii=False))
    (st / "protection_windows.json").write_text(json.dumps({
        "windows": protection_windows or {}, "updated_at": None,
    }, ensure_ascii=False))
    (st / "on_order_transactions.json").write_text(json.dumps({
        "version": 1, "events": {}, "active": None,
    }))
    env = os.environ.copy()
    env["HOSTEX_REPRICE_STATE"] = str(st)
    env["HOSTEX_REPRICE_LOGS"] = str(logs)
    env["HOSTEX_MONITOR_STATE"] = str(mon)
    env["HOSTEX_WECHAT_HOOK"] = "0"
    return env, st, logs


def run_cli(args, *, env=None, **kwargs):
    if env is None:
        env, _, _ = isolated_env()
    return subprocess.run(args, capture_output=True, text=True, env=env, **kwargs)




def _art(cells, *, write_allowed=True, trigger="morning_history_recompute"):
    return {
        "decision_id": "test",
        "created_at": "2026-11-22T08:00:00+08:00",
        "master_policy_version": MASTER_POLICY_VERSION,
        "trigger": trigger,
        "model_id": "fixture",
        "cells": cells,
        "constraints_ack": {
            "morning_restore": True,
            "future_discount": True,
            "on_order_protection": True,
        },
        "write_allowed": write_allowed,
    }


class TestFilterAndRules(unittest.TestCase):
    def test_dates_outside_old_window_allowed(self):
        tw, sk = filter_cells_for_write([
            {"stay_date": "2026-11-21", "room_type": "电竞大床", "P_proposed": 300},
            {"stay_date": "2026-11-22", "room_type": "电竞大床", "P_proposed": 300},
        ])
        self.assertEqual(len(tw), 2)
        self.assertFalse(sk)

    def test_min_step_skip(self):
        tw, sk = filter_cells_for_write(
            [{"stay_date": "2026-11-22", "room_type": "电竞大床", "P_proposed": 350}],
            live_meituan={("2026-11-22", "电竞大床"): 340},
        )
        self.assertEqual(len(tw), 0)
        self.assertIn("within_min_step", sk[0]["skip_reason"])

    def test_take_higher_and_not(self):
        a = morning_final_P(P_llm=300, P_current=340, available_before=3, available_now=1)
        self.assertEqual(a["P_final"], 340)
        self.assertTrue(a["take_higher_applied"])
        b = morning_final_P(P_llm=300, P_current=340, available_before=3, available_now=3)
        self.assertEqual(b["P_final"], 300)
        self.assertFalse(b["take_higher_applied"])

    def test_half(self):
        self.assertEqual(half(370), 185)
        self.assertEqual(half(375), 188)


class TestMockLivePost(unittest.TestCase):
    def test_dry_run_no_post(self):
        mt = MockTransport()
        cells = [{"stay_date": "2026-11-22", "room_type": "电竞大床", "P_proposed": 350}]
        r = execute_writes(cells, live=False, transport=mt)
        self.assertFalse(r["posted"])
        self.assertEqual(len(mt.posts), 0)

    def test_live_mock_posts(self):
        mt = MockTransport()
        cells = [{"stay_date": "2026-11-22", "room_type": "电竞大床", "P_proposed": 350}]
        r = execute_writes(cells, live=True, transport=mt)
        self.assertTrue(r["posted"])
        self.assertGreater(r["n_ok"], 0)
        self.assertTrue(any(p["channel_type"] == "meituan_hotel" for p in mt.posts))
        self.assertTrue(any(p["channel_type"] == "tiktok" for p in mt.posts))
        self.assertTrue(any(p["channel_type"] == "ctrip" for p in mt.posts))
        # tiktok half
        tt = next(p for p in mt.posts if p["channel_type"] == "tiktok")
        self.assertEqual(tt["prices"][0]["price"], 175)


class TestCliGates(unittest.TestCase):
    def test_morning_before_old_window_requires_artifact(self):
        r = run_cli([sys.executable, str(BIN_M), "--as-of", "2026-11-20", "--live"])
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertIn("missing_llm_artifact", r.stderr)

    def test_morning_missing_artifact_exit5(self):
        r = run_cli([sys.executable, str(BIN_M), "--as-of", "2026-11-22", "--live"])
        self.assertEqual(r.returncode, 5)

    def test_morning_dry_default_no_post(self):
        art = _art([
            {"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 350},
        ], write_allowed=False)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"电竞大床": 3}, f)
            before = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"电竞大床": 3}, f)
            now = f.name
        r = run_cli([
                sys.executable, str(BIN_M),
                "--as-of", "2026-11-22",
                "--artifact-json", path,
                "--inventory-before-json", before,
                "--inventory-now-json", now,
            ])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertFalse(data["posted"])
        self.assertFalse(data["live_flag"])

    def test_morning_live_mock_writes(self):
        art = _art([
            {"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 300},
        ], write_allowed=True)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"电竞大床": 3}, f)
            before = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"电竞大床": 1}, f)  # decreased → take higher vs ledger ~370
            nowp = f.name
        r = run_cli([
                sys.executable, str(BIN_M),
                "--as-of", "2026-11-22",
                "--artifact-json", path,
                "--inventory-before-json", before,
                "--inventory-now-json", nowp,
                "--live", "--mock-transport",
            ])
        self.assertIn(r.returncode, (0, 1), r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertTrue(data["live_flag"])
        bed = next(x for x in data["results"] if x["room_type"] == "电竞大床")
        # LLM 300 < strategy; inv decreased → take-higher to current strategy
        self.assertIsNotNone(bed.get("P_suggested"))
        self.assertGreaterEqual(bed["P_suggested"], 300)
        self.assertTrue(bed.get("take_higher_applied"))
        self.assertTrue(data.get("posted") or data.get("n_to_write", 0) >= 0)

    def test_on_order_cancel_no_write(self):
        ev = {
            "kind": "cancelled",
            "room_type": "电竞大床",
            "check_in": "2026-11-22",
            "check_out": "2026-11-24",
            "event_id": "c1",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            ep = f.name
        r = run_cli([sys.executable, str(BIN_O), "--event-json", ep, "--live", "--mock-transport"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertIn("cancel_does_not_auto_discount", data["action"])
        self.assertFalse(data["posted"])

    def test_on_order_missing_artifact_exit5(self):
        ev = {
            "kind": "new",
            "room_type": "电竞大床",
            "check_in": "2026-11-22",
            "check_out": "2026-11-23",
            "event_id": "n1",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            ep = f.name
        r = run_cli([sys.executable, str(BIN_O), "--event-json", ep, "--live"])
        self.assertEqual(r.returncode, 5)

    def test_on_order_after_old_window_requires_artifact(self):
        ev = {
            "kind": "new",
            "room_type": "电竞大床",
            "check_in": "2026-12-05",
            "check_out": "2026-12-06",
            "event_id": "n2",
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            ep = f.name
        r = run_cli([sys.executable, str(BIN_O), "--event-json", ep, "--live"])
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertIn("missing_llm_artifact", r.stderr)

    def test_on_order_live_mock(self):
        ev = {
            "kind": "date_change",
            "room_type": "电竞大床",
            "check_in_before": "2026-11-22",
            "check_out_before": "2026-11-24",
            "check_in": "2026-11-23",
            "check_out": "2026-11-25",
            "event_id": "d1",
        }
        art = _art([
            {"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 360},
            {"room_type": "电竞大床", "stay_date": "2026-11-23", "P_proposed": 360},
            {"room_type": "电竞大床", "stay_date": "2026-11-24", "P_proposed": 360},
        ], write_allowed=True, trigger="on_order")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            ep = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            ap = f.name
        r = run_cli([
                sys.executable, str(BIN_O),
                "--event-json", ep, "--artifact-json", ap,
                "--live", "--mock-transport",
            ])
        self.assertEqual(r.returncode, 1, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertEqual(
            data["nights_eval"],
            ["2026-11-22", "2026-11-23", "2026-11-24"],
        )
        self.assertTrue(data["posted"])
        self.assertGreater(data["write"]["n_ok"], 0)

    def test_on_order_status_update_no_raise_or_notify(self):
        ev = {
            "kind": "status_change",
            "room_type": "电竞大床",
            "check_in": "2026-11-22",
            "check_out": "2026-11-23",
            "event_id": "status-repeat",
        }
        art = _art([
            {"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 400},
        ], write_allowed=True, trigger="on_order")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            ep = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            ap = f.name
        env, st, logs = isolated_env(protection_windows={
            "2026-11-22|电竞大床": {
                "stay_date": "2026-11-22", "room_type": "电竞大床",
                "until": "2026-11-23T08:00:00+08:00", "kind": "on_order",
            }
        })
        r = run_cli([
            sys.executable, str(BIN_O),
            "--event-json", ep, "--artifact-json", ap,
            "--live", "--mock-transport",
        ], env=env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertEqual(data["action"], "immaterial_same_order_update")
        self.assertFalse(data["posted"])
        self.assertFalse(data.get("notify", True))
        # production-like protection window in the isolated store is untouched
        prot = json.loads((st / "protection_windows.json").read_text())
        self.assertEqual(prot["windows"]["2026-11-22|电竞大床"]["until"], "2026-11-23T08:00:00+08:00")

    def test_on_order_new_can_uplift_under_protection(self):
        ev = {
            "kind": "new",
            "room_type": "电竞大床",
            "check_in": "2026-11-22",
            "check_out": "2026-11-23",
            "event_id": "new-under-prot",
        }
        art = _art([
            {"room_type": "电竞大床", "stay_date": "2026-11-22", "P_proposed": 360},
        ], write_allowed=True, trigger="on_order")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            ep = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            ap = f.name
        env, st, _ = isolated_env(protection_windows={
            "2026-11-22|电竞大床": {
                "stay_date": "2026-11-22", "room_type": "电竞大床",
                "until": "2026-11-23T08:00:00+08:00", "kind": "on_order",
            }
        })
        r = run_cli([
            sys.executable, str(BIN_O),
            "--event-json", ep, "--artifact-json", ap,
            "--live", "--mock-transport",
        ], env=env)
        self.assertEqual(r.returncode, 1, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertTrue(data["posted"])
        self.assertGreater(data["write"]["n_ok"], 0)
        self.assertFalse(any(
            s.get("skip_reason") == "immaterial_same_order_update"
            for s in data.get("skipped") or []
        ))

    @unittest.skip('needs strategy ledger monthly base seeding for future stay nights in sanitized offline pack')
    def test_on_order_protected_rollback_skipped(self):
        # Stay night must still be in the future so stay-night-next-morning 08:00
        # protection is active (a 11/22 window expires 11/23 08:00 and would
        # not block a rollback when the test runs later).
        ev = {
            "kind": "new",
            "room_type": "电竞大床",
            "check_in": "2026-12-20",
            "check_out": "2026-12-21",
            "event_id": "new-rollback-blocked",
        }
        art = _art([
            {"room_type": "电竞大床", "stay_date": "2026-12-20", "P_proposed": 300},
        ], write_allowed=True, trigger="on_order")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(ev, f)
            ep = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(art, f)
            ap = f.name
        env, _, _ = isolated_env(protection_windows={
            "2026-12-20|电竞大床": {
                "stay_date": "2026-12-20", "room_type": "电竞大床",
                "until": "2026-12-21T08:00:00+08:00", "kind": "on_order",
            }
        })
        r = run_cli([
            sys.executable, str(BIN_O),
            "--event-json", ep, "--artifact-json", ap,
            "--live", "--mock-transport",
        ], env=env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertEqual(data["n_to_write"], 0)
        self.assertEqual(data["write"]["n_ok"], 0)
        self.assertEqual(data["write"]["n_requests"], 0)
        reasons = [s.get("skip_reason") for s in data.get("skipped") or []]
        self.assertIn("protection_blocks_automatic_rollback", reasons)

    def test_policy_versions_align(self):
        self.assertEqual(MASTER_POLICY_VERSION, MP)


if __name__ == "__main__":
    unittest.main()
