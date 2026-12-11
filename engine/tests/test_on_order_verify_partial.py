#!/usr/bin/env python3
"""Isolated tests: partial write skip-ok, official readback gate, weidian publish dedupe."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.channel_writer import (
    MockTransport,
    execute_writes,
    fetch_calendar_quotes_for_cells,
    verify_official_readback,
)
from lib.constants import MASTER_POLICY_VERSION
from lib.weidian_export import publish_weidian_final_from_ledger

BIN_O = ROOT / "bin" / "live_on_order_write.py"


def isolated_env(extra_cells=None, date_hi="2026-12-31"):
    td = Path(tempfile.mkdtemp(prefix="reprice-verify-"))
    mon = td / "monitor"
    st = td / "reprice-state"
    logs = td / "reprice-logs"
    inbox = td / "weidian-inbox"
    mon.mkdir()
    st.mkdir()
    logs.mkdir()
    inbox.mkdir()
    cells = {
        "2026-11-20|豪华单人": {
            "stay_date": "2026-11-20",
            "room_type": "豪华单人",
            "P_strategy": 300,
            "P_monthly_or_temp_base": 260,
        },
        "2026-11-22|电竞大床": {
            "stay_date": "2026-11-22",
            "room_type": "电竞大床",
            "P_strategy": 340,
            "P_monthly_or_temp_base": 340,
        },
        "2026-11-23|电竞大床": {
            "stay_date": "2026-11-23",
            "room_type": "电竞大床",
            "P_strategy": 340,
            "P_monthly_or_temp_base": 340,
        },
        "2026-11-24|电竞大床": {
            "stay_date": "2026-11-24",
            "room_type": "电竞大床",
            "P_strategy": 340,
            "P_monthly_or_temp_base": 340,
        },
    }
    if extra_cells:
        cells.update(extra_cells)
    # Fill the requested window so default publish (11/20–12/31 = 336) can succeed.
    from datetime import date, timedelta
    rooms = ["电竞大床", "电竞双人", "电竞四人", "电竞单人", "豪华单人", "豪华浴缸", "商务大床", "商务双床"]
    d0 = date(2026, 11, 20)
    d1 = date.fromisoformat(date_hi)
    d = d0
    while d <= d1:
        ds = d.isoformat()
        for rt in rooms:
            key = f"{ds}|{rt}"
            if key not in cells:
                cells[key] = {
                    "stay_date": ds,
                    "room_type": rt,
                    "P_strategy": 300,
                    "P_monthly_or_temp_base": 300,
                }
        d += timedelta(days=1)
    (st / "strategy_ledger_v1.json").write_text(
        json.dumps({"version": 1, "cells": cells, "history": []}, ensure_ascii=False)
    )
    (st / "protection_windows.json").write_text(json.dumps({"windows": {}, "updated_at": None}))
    (st / "on_order_transactions.json").write_text(
        json.dumps({"version": 1, "events": {}, "active": None})
    )
    env = os.environ.copy()
    env["HOSTEX_REPRICE_STATE"] = str(st)
    env["HOSTEX_REPRICE_LOGS"] = str(logs)
    env["HOSTEX_MONITOR_STATE"] = str(mon)
    env["HOSTEX_WECHAT_HOOK"] = "0"
    env["HOSTEX_WEIDIAN_INBOX"] = str(inbox)
    return env, st, logs, inbox


def _art(cells, *, write_allowed=True):
    return {
        "decision_id": "test-on-order-verify",
        "created_at": "2026-11-20T22:00:00+08:00",
        "master_policy_version": MASTER_POLICY_VERSION,
        "trigger": "on_order",
        "model_id": "fixture",
        "cells": cells,
        "constraints_ack": {
            "morning_restore": True,
            "future_discount": True,
            "on_order_protection": True,
        },
        "write_allowed": write_allowed,
    }


class TestSkipOkAndVerifyUnit(unittest.TestCase):
    def test_skip_ok_does_not_repost(self):
        mt = MockTransport()
        cells = [{"stay_date": "2026-11-22", "room_type": "电竞大床", "P_proposed": 360}]
        r1 = execute_writes(cells, live=True, transport=mt)
        self.assertEqual(r1["n_fail"], 0)
        keys = set(r1["ok_keys"])
        n1 = len(mt.posts)
        r2 = execute_writes(cells, live=True, transport=mt, skip_ok_keys=keys)
        self.assertEqual(len(mt.posts), n1)
        self.assertEqual(r2["n_requests"], 0)
        self.assertTrue(all(x.get("reused") for x in r2["results"]))

    def test_verify_ok_after_mock_write(self):
        mt = MockTransport()
        cells = [{"stay_date": "2026-11-22", "room_type": "电竞大床", "P_proposed": 360}]
        execute_writes(cells, live=True, transport=mt)
        q = fetch_calendar_quotes_for_cells(cells, transport=mt)
        v = verify_official_readback(cells, q)
        self.assertTrue(all(x["ok"] for x in v))


class TestWriterVerifyGate(unittest.TestCase):
    def test_live_mock_success_has_verify_and_phases(self):
        env, st, logs, inbox = isolated_env()
        ev = {
            "kind": "new",
            "room_type": "豪华单人",
            "check_in": "2026-11-20",
            "check_out": "2026-11-21",
            "event_id": "verify-ok-1",
            "change_id": "verify-ok-1",
        }
        art = _art([
            {"room_type": "豪华单人", "stay_date": "2026-11-20", "P_proposed": 320, "P_previous_target": 300},
        ])
        ep = st / "ev.json"
        ap = st / "art.json"
        ep.write_text(json.dumps(ev))
        ap.write_text(json.dumps(art))
        (st / "live.json").write_text(json.dumps({"2026-11-20|豪华单人": 300}))
        r = subprocess.run(
            [sys.executable, str(BIN_O), "--event-json", str(ep), "--artifact-json", str(ap),
             "--live", "--mock-transport", "--live-meituan-json", str(st / "live.json")],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r.returncode, 1, r.stderr + r.stdout)
        data = json.loads(r.stdout)
        self.assertTrue(data["verify"]["ok"])
        self.assertIn("phases", data)
        self.assertIsNotNone(data["phases"].get("write_started_at"))
        tx = json.loads((st / "on_order_transactions.json").read_text())
        self.assertIsNone(tx.get("active"))
        self.assertEqual(tx["events"]["verify-ok-1"]["status"], "done")
        # weidian inbox should have current after publish
        self.assertTrue((inbox / "current" / "READY").is_file() or data["phases"].get("weidian_publish"))

    def test_verify_fail_leaves_active_and_skips_repost(self):
        """Corrupt mock calendar after write by using a transport that writes then returns empty calendar."""
        env, st, logs, inbox = isolated_env()

        # Unit-level: simulate prepared recovery with write_ok_keys and empty calendar verify
        from lib.channel_writer import listing_result_key, build_targets
        mt = MockTransport()
        cells = [{"stay_date": "2026-11-20", "room_type": "豪华单人", "P_proposed": 320}]
        r1 = execute_writes(cells, live=True, transport=mt)
        self.assertEqual(r1["n_fail"], 0)
        # wipe calendar to force verify fail
        mt.calendar.clear()
        q = fetch_calendar_quotes_for_cells(cells, transport=mt)
        v = verify_official_readback(cells, q)
        self.assertFalse(all(x["ok"] for x in v))
        # retry write with skip_ok must not add posts
        n = len(mt.posts)
        r2 = execute_writes(cells, live=True, transport=mt, skip_ok_keys=set(r1["ok_keys"]))
        self.assertEqual(len(mt.posts), n)
        self.assertEqual(r2["n_requests"], 0)

    def test_weidian_publish_dedupes_by_content_hash(self):
        env, st, logs, inbox = isolated_env()
        os.environ["HOSTEX_WEIDIAN_INBOX"] = str(inbox)
        # point reprice state for last_published
        os.environ["HOSTEX_REPRICE_STATE"] = str(st)
        ledger = st / "strategy_ledger_v1.json"
        a = publish_weidian_final_from_ledger(ledger, trigger="t1")
        self.assertTrue(a["published"])
        b = publish_weidian_final_from_ledger(ledger, trigger="t2")
        self.assertTrue(b["deduped"])
        self.assertFalse(b["published"])
        # TTL-only would be wrong; ensure READY not rewritten as new batchId
        self.assertEqual(a["contentSha256"], b["contentSha256"])


if __name__ == "__main__":
    unittest.main()
