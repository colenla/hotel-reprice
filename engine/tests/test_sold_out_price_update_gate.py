"""Sold-out cell price updates stay blocked by default; only explicit CLI authorization may lift the gate."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin" / "live_manual_review_write.py"


def _load():
    spec = importlib.util.spec_from_file_location("live_manual_review_write_soldout_test", BIN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _today():
    return date(2026, 11, 26).isoformat()


def _cell(rt, stay, cur, proposed, reason="user authorized sold-out test"):
    return {
        "room_type": rt,
        "stay_date": stay,
        "P_previous_target": cur,
        "P_live_observed": cur,
        "P_proposed": proposed,
        "reason": reason,
    }


class SoldOutPriceUpdateGateTest(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.rt = "电竞大床"
        self.stay = _today()
        self.quotes = [{
            "channel_type": "meituan_hotel",
            "listing_id": "1",
            "stay_date": self.stay,
            "room_type": self.rt,
            "price": 360,
        }]
        self.inventory = {f"{self.stay}|{self.rt}": 0}
        self.ledger = mock.Mock()
        self.ledger.get.return_value = {"P_strategy": 360}
        self.protection = mock.Mock()
        self.protection.active.return_value = False
        self.artifact = {
            "decision_id": "manual-review-soldout-gate-test",
            "created_at": "2026-11-26T16:57:00+08:00",
            "master_policy_version": "2026-11-19-t30-user",
            "trigger": "manual_review",
            "model_id": "test-soldout-gate",
            "write_allowed": True,
            "constraints_ack": {
                "morning_restore": True,
                "future_discount": True,
                "on_order_protection": True,
            },
            "unauthorized_params": [],
            "review_scope": {"start_date": self.stay, "end_date": self.stay, "room_types": [self.rt]},
            "cells": [_cell(self.rt, self.stay, 360, 460)],
        }

    def _prepare(self, **kwargs):
        with mock.patch.object(self.mod, "build_targets", return_value={self.rt: []}), \
             mock.patch.object(self.mod, "now_sh_dt") as now, \
             mock.patch.object(self.mod, "validate") as val:
            class V:
                ok = True
                write_allowed = True
                errors = []
            val.return_value = V()
            now.return_value.date.return_value = date.fromisoformat(self.stay)
            return self.mod.prepare(
                self.artifact,
                self.ledger,
                self.quotes,
                self.inventory,
                self.protection,
                **kwargs,
            )

    def test_default_refuses_sold_out_price_change(self):
        with self.assertRaisesRegex(RuntimeError, "sold-out cell cannot be changed"):
            self._prepare()

    def test_flag_without_authorization_source_still_refuses(self):
        with self.assertRaisesRegex(RuntimeError, "sold-out cell cannot be changed"):
            self._prepare(allow_sold_out_price_update=True, sold_out_authorization_source=None)

    def test_authorized_flag_allows_sold_out_price_change(self):
        plan = self._prepare(
            allow_sold_out_price_update=True,
            sold_out_authorization_source="t192u; t192s914 allow sold-out 电竞大床 460/450/450/440/440",
        )
        self.assertEqual(len(plan["to_write"]), 1)
        self.assertEqual(plan["to_write"][0]["P_proposed"], 460)
        sov = plan["user_authorized_sold_out_price_update"]
        self.assertEqual(sov["authorization_source"], "t192u; t192s914 allow sold-out 电竞大床 460/450/450/440/440")
        self.assertEqual(sov["cells"][0]["physical_available"], 0)
        self.assertEqual(sov["cells"][0]["P_before"], 360)
        self.assertEqual(sov["cells"][0]["P_after"], 460)

    def test_hold_on_sold_out_cell_still_ok_without_flag(self):
        self.artifact["cells"] = [_cell(self.rt, self.stay, 360, 360)]
        plan = self._prepare()
        self.assertEqual(plan["to_write"], [])
        self.assertEqual(plan["effective"][0]["P_proposed"], 360)
        self.assertNotIn("user_authorized_sold_out_price_update", plan)

    def test_cli_sold_out_flag_requires_authorization_source(self):
        with tempfile.TemporaryDirectory() as td:
            argv = [
                "--artifact-json", str(Path(td) / "a.json"),
                "--run-dir", td,
                "--owner-file", str(Path(td) / "o.json"),
                "--allow-sold-out-price-update",
            ]
            with self.assertRaises(SystemExit):
                self.mod.main(argv)

    def test_cli_authorization_source_alone_still_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            argv = [
                "--artifact-json", str(Path(td) / "a.json"),
                "--run-dir", td,
                "--owner-file", str(Path(td) / "o.json"),
                "--authorization-source", "t192u",
            ]
            with self.assertRaises(SystemExit):
                self.mod.main(argv)


if __name__ == "__main__":
    unittest.main()
