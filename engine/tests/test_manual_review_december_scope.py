"""Manual review may extend past this month when start is today; diverged Meituan twins resolve via Ctrip net-band and are written to align."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin" / "live_manual_review_write.py"


def _load():
    spec = importlib.util.spec_from_file_location("live_manual_review_write_dec_scope_test", BIN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _cell(rt, stay, cur, proposed, reason="december scope test"):
    return {
        "room_type": rt,
        "stay_date": stay,
        "P_previous_target": cur,
        "P_live_observed": cur,
        "P_proposed": proposed,
        "reason": reason,
    }


class DecemberScopeAndMeituanResolveTest(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.today = date(2026, 11, 26)
        self.rt = "商务大床"
        self.rooms = ["电竞大床", "商务大床"]

    def _quotes(self, stay, rt, mei_prices, ctrip=None, tiktok=None, lids=None):
        rows = []
        lids = lids or [str(i + 1) for i in range(len(mei_prices))]
        for lid, p in zip(lids, mei_prices):
            rows.append({"channel_type": "meituan_hotel", "listing_id": lid, "stay_date": stay, "room_type": rt, "price": p})
        if ctrip is not None:
            rows.append({"channel_type": "ctrip", "listing_id": "c1", "stay_date": stay, "room_type": rt, "price": ctrip})
        if tiktok is not None:
            rows.append({"channel_type": "tiktok", "listing_id": "t1", "stay_date": stay, "room_type": rt, "price": tiktok})
        return rows

    def test_primary_unique_meituan(self):
        cells = [_cell("电竞大床", "2026-12-01", 390, 440)]
        quotes = self._quotes("2026-12-01", "电竞大床", [390], ctrip=343.2, tiktok=195)
        self.assertEqual(self.mod.primary_prices(quotes, cells), {"2026-12-01|电竞大床": 390})

    def test_primary_divergent_resolves_via_ctrip_band(self):
        cells = [_cell("商务大床", "2026-12-10", 380, 300)]
        quotes = self._quotes("2026-12-10", "商务大床", [380, 128], ctrip=334.4, tiktok=140, lids=["LISTING_MEITUAN_07", "LISTING_CHAOTUAN_02"])
        self.assertEqual(self.mod.primary_prices(quotes, cells), {"2026-12-10|商务大床": 380})
        self.assertTrue(self.mod.meituan_divergent(quotes, cells[0]))

    def test_primary_divergent_without_ctrip_match_refuses(self):
        cells = [_cell("商务大床", "2026-12-10", 380, 300)]
        quotes = self._quotes("2026-12-10", "商务大床", [380, 128], ctrip=200.0)
        with self.assertRaisesRegex(RuntimeError, "missing/ambiguous standard\\+super Meituan P"):
            self.mod.primary_prices(quotes, cells)

    def test_past_start_still_refused(self):
        art = self._artifact("2026-11-25", "2026-12-31", [])
        with self.assertRaisesRegex(RuntimeError, "must start today"):
            self._prepare(art, quotes=[], inventory={}, today=self.today)

    def test_cross_month_scope_starting_today_is_allowed(self):
        from datetime import timedelta
        start, end = "2026-11-26", "2026-12-01"
        cells = []
        quotes = []
        inv = {}
        d0=date.fromisoformat(start)
        dates=[]
        while d0<=date.fromisoformat(end):
            dates.append(d0.isoformat()); d0+=timedelta(days=1)
        def price_for(stay, rt):
            if stay < "2026-12-01":
                return (460, 460) if rt=="电竞大床" else (300, 300)
            return (390, 440) if rt=="电竞大床" else (230, 300)
        prices={(stay,rt):price_for(stay,rt) for stay in dates for rt in self.rooms}
        for stay in dates:
            for rt in self.rooms:
                cur, prop = prices[(stay, rt)]
                cells.append(_cell(rt, stay, cur, prop, reason="curve"))
                # new date 12/01 needs base_initialization; 11/26-30 have ledger
                if stay >= "2026-12-01":
                    cells[-1]["base_initialization"] = {
                        "P_live_observed": cur,
                        "P_base_llm": 300 if rt == "商务大床" else 440,
                        "source": "test",
                    }
                quotes.extend(self._quotes(stay, rt, [cur], ctrip=round(cur * 0.88, 1), tiktok=int(round(cur / 2))))
                inv[f"{stay}|{rt}"] = 3
        art = self._artifact(start, end, cells, rooms=self.rooms)
        ledger = mock.Mock()
        def _get(ds, rt):
            return {"P_strategy": prices[(ds, rt)][0]} if ds < "2026-12-01" else None
        ledger.get.side_effect = _get
        plan = self._prepare(art, quotes=quotes, inventory=inv, today=self.today, ledger=ledger, rooms=self.rooms)
        written = {(c["stay_date"], c["room_type"]): c["P_proposed"] for c in plan["to_write"]}
        self.assertEqual(written[("2026-12-01", "电竞大床")], 440)
        self.assertEqual(written[("2026-12-01", "商务大床")], 300)
        self.assertNotIn(("2026-11-26", "电竞大床"), written)
        self.assertNotIn(("2026-11-26", "商务大床"), written)

    def test_divergent_listings_are_written_to_align_even_if_primary_already_at_target(self):
        stay = "2026-12-25"
        rt = "电竞单人"
        cells = [_cell(rt, stay, 260, 260, reason="align twin")]
        cells[0]["base_initialization"] = {"P_live_observed": 260, "P_base_llm": 250, "source": "test"}
        quotes = self._quotes(stay, rt, [260, 118], ctrip=228.8, tiktok=130, lids=["LISTING_MEITUAN_04", "LISTING_CHAOTUAN_01"])
        inv = {f"{stay}|{rt}": 4}
        art = self._artifact(stay, stay, cells, rooms=[rt])
        # start must be today — patch today to 12/25 for this isolated case
        ledger = mock.Mock()
        ledger.get.return_value = None
        plan = self._prepare(art, quotes=quotes, inventory=inv, today=date(2026, 12, 25), ledger=ledger, rooms=[rt])
        self.assertEqual(len(plan["to_write"]), 1)
        self.assertEqual(plan["to_write"][0]["P_proposed"], 260)
        self.assertTrue(plan["decisions"][0]["meituan_divergent"])
        self.assertIn("align diverged Meituan", plan["decisions"][0]["reason"])

    def _artifact(self, start, end, cells, rooms=None):
        rooms = rooms or [self.rt]
        return {
            "decision_id": "manual-review-dec-scope-test",
            "created_at": "2026-11-26T18:00:00+08:00",
            "master_policy_version": "2026-11-19-t30-user",
            "trigger": "manual_review",
            "model_id": "test-dec-scope",
            "write_allowed": True,
            "constraints_ack": {"morning_restore": True, "future_discount": True, "on_order_protection": True},
            "unauthorized_params": [],
            "review_scope": {"start_date": start, "end_date": end, "room_types": rooms},
            "cells": cells,
        }

    def _prepare(self, artifact, *, quotes, inventory, today, ledger=None, rooms=None):
        rooms = rooms or [self.rt]
        if ledger is None:
            ledger = mock.Mock()
            ledger.get.return_value = {"P_strategy": 0}
        with mock.patch.object(self.mod, "build_targets", return_value={rt: [] for rt in rooms}), \
             mock.patch.object(self.mod, "now_sh_dt") as now, \
             mock.patch.object(self.mod, "validate") as val:
            class V:
                ok = True
                write_allowed = True
                errors = []
            val.return_value = V()
            now.return_value.date.return_value = today
            return self.mod.prepare(artifact, ledger, quotes, inventory, mock.Mock(active=mock.Mock(return_value=False)))


if __name__ == "__main__":
    unittest.main()
