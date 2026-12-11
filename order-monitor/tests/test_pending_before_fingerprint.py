#!/usr/bin/env python3
"""Offline: pending must be durable before fingerprint baseline advances."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "bin" / "order_monitor_readonly.py"


def load_mod():
    spec = importlib.util.spec_from_file_location("order_monitor_readonly", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(mod)
    return mod


class PendingBeforeFingerprint(unittest.TestCase):
    def test_change_id_and_merge(self):
        m = load_mod()
        cid = m.change_id_for("abc", "fp1", "new")
        self.assertEqual(cid, "abc:fp1:new")
        merged = m.merge_pending_items(
            [{"change_id": "a", "x": 1}],
            [{"change_id": "a", "x": 2}, {"change_id": "b", "x": 3}],
        )
        by = {i["change_id"]: i for i in merged}
        self.assertEqual(by["a"]["x"], 2)
        self.assertEqual(by["b"]["x"], 3)

    def test_save_pending_order_helpers(self):
        m = load_mod()
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pending = td / "pending_on_order_changes.json"
            items = [{
                "change_id": "sk:fp:new",
                "change_kind": "new",
                "stay_key": "sk",
                "fingerprint": "fp",
                "room_type": "电竞单人",
                "check_in": "2026-11-22",
                "check_out": "2026-11-23",
                "nights_eval": ["2026-11-22"],
            }]
            m.save_pending_changes(items, path=pending)
            self.assertTrue(pending.is_file())
            loaded = m.load_pending_changes(path=pending)
            self.assertEqual(loaded[0]["change_id"], "sk:fp:new")

    def test_pending_helper_build_event_and_mark_done(self):
        import sys, uuid
        sys.path.insert(0, str(ROOT / "bin"))
        import pipeline_sync as ps
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            ps.STATE = td
            ps.LOCK_PATH = td / "lock"
            ps.PENDING = td / "pending_on_order_changes.json"
            ps.PROCESSED = td / "processed_on_order_change_ids.json"
            ps.CLAIMS_DIR = td / "claims"
            ps.CYCLE_LEASE = td / "cycle.json"
            ps.WRITE_LOCK = td / "write.lock"
            ps.NEST = 0
            item = {
                "change_id": "sk:fp:new",
                "change_kind": "new",
                "stay_key": "sk",
                "room_type": "电竞单人",
                "check_in": "2026-11-22",
                "check_out": "2026-11-23",
                "nights_eval": ["2026-11-22"],
                "channel_type": "meituan_hotel",
            }
            ps.append_pending_items([item])
            ev = ps.build_event(item)
            self.assertEqual(ev["kind"], "new")
            self.assertEqual(ev["event_id"], "sk:fp:new")
            self.assertEqual(ev["room_type"], "电竞单人")
            owner = str(uuid.uuid4())
            self.assertTrue(ps.claim_change("sk:fp:new", owner)["ok"])
            self.assertTrue(ps.mark_done("sk:fp:new", owner)["ok"])
            self.assertEqual(ps.list_open()["n_open"], 0)


class MutexScript(unittest.TestCase):
    def test_mutex_script_exists_and_runs_echo(self):
        import subprocess
        script = ROOT / "bin" / "with_on_order_mutex.sh"
        env = dict(**{k: v for k, v in dict(**__import__("os").environ).items()})
        with tempfile.TemporaryDirectory() as td:
            lock = str(Path(td) / "lock")
            env["ON_ORDER_PIPELINE_LOCK"] = lock
            env["ON_ORDER_MUTEX_WAIT_S"] = "5"
            r = subprocess.run([str(script), "bash", "-lc", "echo mutex_ok"], capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("mutex_ok", r.stdout)


if __name__ == "__main__":
    unittest.main()
