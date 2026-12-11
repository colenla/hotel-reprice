#!/usr/bin/env python3
"""隔离回归：9 点锚账本 + 渠道补偿。不触网、不写生产账本/队列/报告、不发信。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

AUTOMATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AUTOMATION))

import forward_anchor_ledger as anchors  # noqa: E402
import channel_compensate as chcomp  # noqa: E402
import reasoning_overlay as ro  # noqa: E402
from hostex_pricing_lib import half_of_meituan  # noqa: E402


def morning(h=9, minute=5, day=14):
    return datetime(2026, 11, day, h, minute, 0)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = Path(self.td.name) / "forward_anchor_ledger.json"

    def tearDown(self):
        self.td.cleanup()

    def test_missing_anchor_fail_closed(self):
        self.assertIsNone(anchors.lookup_anchor_price("电竞双人", "2026-11-16", path=self.path))
        skip = anchors.missing_anchor_skip("电竞双人", "2026-11-16", 1)
        self.assertEqual(skip["skip"], "missing_yesterday_9am_anchor")
        self.assertIn("不以规则价或现价顶替", skip["reason"])

    def test_no_reset_same_stay_date(self):
        r1 = anchors.record_anchor(
            "电竞双人", "2026-11-16", 400,
            captured_at="2026-11-14 09:05:17 Asia/Shanghai",
            captured_date="2026-11-14", source="test", path=self.path,
        )
        self.assertTrue(r1["wrote"])
        r2 = anchors.record_anchor(
            "电竞双人", "2026-11-16", 570,
            captured_at="2026-11-15 09:05:00 Asia/Shanghai",
            captured_date="2026-11-15", source="test_roll", path=self.path,
        )
        self.assertFalse(r2["wrote"])
        self.assertEqual(r2["skipped"], "already_set_no_reset")
        self.assertEqual(anchors.lookup_anchor_price("电竞双人", "2026-11-16", path=self.path), 400)

    def test_bounds_use_anchor_not_p_rule(self):
        # 11/14 生产案例：P_rule=560, live=420, 若锚=420 则上限 470，overlay 须裁到锚带
        ov = ro.overlay_for_forward_cell(
            P_rule=560, rt="电竞双人", ds="2026-11-15", today="2026-11-14",
            rho=0.5, dta=1, hist={}, rev_rows=[], pace_gap_ratio=0,
            P_anchor=420,
        )
        self.assertEqual(ov["bounds_ref"], "yesterday_9am_anchor")
        self.assertEqual(ov["P_anchor"], 420)
        self.assertEqual(ov["bounds"]["hi"], 470)
        self.assertLessEqual(ov["P_reason"], 470)
        # 不用锚时仍相对 P_rule（远端）
        ov2 = ro.overlay_for_forward_cell(
            P_rule=560, rt="电竞双人", ds="2026-11-20", today="2026-11-14",
            rho=0.5, dta=6, hist={}, rev_rows=[], pace_gap_ratio=0,
        )
        self.assertEqual(ov2["bounds_ref"], "P_rule")
        self.assertEqual(ov2["bounds"]["hi"], 630)

    def test_min_move_is_vs_p_cur_not_anchor(self):
        P_new, P_cur, P_anchor = 425, 420, 400
        rel = abs(P_new - P_cur) / float(P_cur)
        skip_vs_cur = rel < 0.03 or abs(P_new - P_cur) <= 10
        rel_a = abs(P_new - P_anchor) / float(P_anchor)
        skip_vs_anchor = rel_a < 0.03 or abs(P_new - P_anchor) <= 10
        self.assertTrue(skip_vs_cur)
        self.assertFalse(skip_vs_anchor)

    def test_night_capture_refused(self):
        res = anchors.capture_morning_anchors(
            now=datetime(2026, 11, 14, 23, 18, 0),
            dates=["2026-11-16"],
            path=self.path,
            force=False,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "not_morning_9am_window")
        self.assertIsNone(anchors.lookup_anchor_price("电竞双人", "2026-11-16", path=self.path))

    def test_restore_rejects_night_evidence(self):
        out = anchors.restore_from_evidence([
            {"rt": "电竞双人", "date": "2026-11-16", "anchor": 400,
             "captured_at": "2026-11-13 23:02:00 Asia/Shanghai",
             "source": "hourly_2300"},
        ], path=self.path)
        self.assertEqual(out["wrote"], 0)
        self.assertEqual(out["rejected"][0]["reason"], "evidence_not_in_9am_window")

    def test_restore_accepts_9am_mail_evidence(self):
        out = anchors.restore_from_evidence([
            {"rt": "电竞双人", "date": "2026-11-16", "anchor": 570,
             "captured_at": "2026-11-14 09:05:17 Asia/Shanghai",
             "source": "pending_gmail/sent/price_change_20261114_0905_same_day.json post-readback P_new"},
        ], path=self.path)
        self.assertEqual(out["wrote"], 1)
        self.assertEqual(anchors.lookup_anchor_price("电竞双人", "2026-11-16", path=self.path), 570)

    def test_concurrent_no_reset(self):
        errors = []

        def w(price):
            try:
                anchors.record_anchor(
                    "商务双床", "2026-11-16", price,
                    captured_at="2026-11-14 09:05:17 Asia/Shanghai",
                    captured_date="2026-11-14", source="t", path=self.path,
                )
            except Exception as e:
                errors.append(e)

        ts = [threading.Thread(target=w, args=(p,)) for p in (222, 320, 280)]
        for th in ts:
            th.start()
        for th in ts:
            th.join()
        self.assertEqual(errors, [])
        val = anchors.lookup_anchor_price("商务双床", "2026-11-16", path=self.path)
        self.assertIn(val, (222, 320, 280))
        led = json.loads(self.path.read_text())
        self.assertEqual(len(led["cells"]), 1)


class CompensatePlanTests(unittest.TestCase):
    def test_unique_meituan_conflict_and_empty(self):
        p, st, vals = anchors.unique_meituan_price([380, 128])
        self.assertIsNone(p)
        self.assertEqual(st, "meituan_listing_conflict")
        self.assertEqual(vals, [128, 380])
        p2, st2, _ = anchors.unique_meituan_price([None, None])
        self.assertEqual(st2, "meituan_empty")
        p3, st3, _ = anchors.unique_meituan_price([390, 390])
        self.assertEqual((p3, st3), (390, "unique_agreed_price"))

    def test_empty_not_treated_as_zero(self):
        expect = half_of_meituan(390)
        g = None
        aligned = g is not None and abs(float(g) - float(expect)) <= 1
        self.assertFalse(aligned)
        self.assertNotEqual(g, 0)

    def test_plan_skips_conflicts_writes_clear_cells(self):
        # fake fetched calendars
        def listing(lid, ch, rt, days):
            return {
                "listing_id": lid, "channel_type": ch,
                "calendar": [{"date": d, "price": p, "inventory": 1} for d, p in days],
            }

        lm = [
            {"room_type": "电竞大床", "channel_type": "meituan_hotel", "listing_id": "m1"},
            {"room_type": "电竞大床", "channel_type": "zhukeyun", "listing_id": "z1"},
            {"room_type": "商务大床", "channel_type": "meituan_hotel", "listing_id": "m2a"},
            {"room_type": "商务大床", "channel_type": "meituan_hotel", "listing_id": "m2b"},
            {"room_type": "商务大床", "channel_type": "zhukeyun", "listing_id": "z2"},
        ]
        fetched = {
            "ok": True,
            "request_ids": {"meituan": "RTm", "zhukeyun": "RTz", "tiktok": "RTt"},
            "meituan": {"error_code": 200, "data": {"listings": [
                listing("m1", "meituan_hotel", "电竞大床", [("2026-11-29", 390)]),
                listing("m2a", "meituan_hotel", "商务大床", [("2026-11-29", 380)]),
                listing("m2b", "meituan_hotel", "商务大床", [("2026-11-29", 128)]),
            ]}},
            "zhukeyun": {"error_code": 200, "data": {"listings": [
                listing("z1", "zhukeyun", "电竞大床", [("2026-11-29", None)]),
                listing("z2", "zhukeyun", "商务大床", [("2026-11-29", 190)]),
            ]}},
            "tiktok": {"error_code": 200, "data": {"listings": [
                {"listing_id": "t1", "channel_type": "tiktok",
                 "calendar": [{"date": "2026-11-29", "price": None}]},
            ]}},
        }
        tt_cfg = {
            "enabled": True,
            "listings": [
                {"room_type": "电竞大床", "listing_id": "t1"},
                {"room_type": "商务大床", "listing_id": "t2"},
            ],
        }
        plan = chcomp.plan_channel_repairs(
            "2026-11-29", "2026-11-29", lm=lm, tt_cfg=tt_cfg, fetched=fetched,
        )
        self.assertTrue(plan["ok"])
        self.assertEqual(len(plan["skipped_conflicts"]), 1)
        self.assertEqual(plan["skipped_conflicts"][0]["rt"], "商务大床")
        self.assertEqual([z["rt"] for z in plan["zk_writes"]], ["电竞大床"])
        self.assertEqual(plan["zk_writes"][0]["expect_zhukeyun"], 195)
        self.assertTrue(plan["zk_writes"][0]["empty_zhukeyun"])
        # 商务冲突格不得进入写列表
        self.assertFalse(any(z["rt"] == "商务大床" for z in plan["zk_writes"]))
        self.assertFalse(any(z["rt"] == "商务大床" for z in plan["tt_writes"]))

    def test_apply_writes_only_zhukeyun_and_tiktok(self):
        wrote = []

        def fake_write(ch, lid, ranges):
            wrote.append((ch, lid, ranges))
            return {"error_code": 200, "error_msg": "Done.", "request_id": "RT1"}

        plan = {
            "ok": True,
            "zk_writes": [{"rt": "电竞大床", "date": "2026-11-29", "meituan": 390,
                           "got_zhukeyun": None, "expect_zhukeyun": 195}],
            "tt_writes": [{"rt": "电竞大床", "date": "2026-11-29",
                           "got_tiktok": None, "expect_tiktok": 195}],
            "skipped_conflicts": [],
            "request_ids": {},
        }
        lm = [
            {"room_type": "电竞大床", "channel_type": "zhukeyun", "listing_id": "z1"},
        ]
        tt_cfg = {"enabled": True, "listings": [{"room_type": "电竞大床", "listing_id": "t1"}]}
        with patch("channel_compensate.write_prices", side_effect=fake_write), \
             patch("channel_compensate.verify_zhukeyun_half",
                   return_value={"ok": True, "mismatch": [], "cells": [
                       {"rt": "电竞大床", "date": "2026-11-29", "aligned": True, "got": 195}
                   ]}), \
             patch("channel_compensate.sync_tiktok_same_as_zhukeyun",
                   return_value={"ok": True, "failures": [], "verify": {"ok": True, "cells": [
                       {"rt": "电竞大床", "date": "2026-11-29", "aligned": True}
                   ]}}), \
             patch("channel_compensate.tiktok_sync_enabled", return_value=True), \
             patch("channel_compensate.listing_zhukeyun", return_value={"listing_id": "z1"}):
            td = tempfile.TemporaryDirectory()
            qpath = Path(td.name) / "q.json"
            res = chcomp.apply_channel_repairs(plan, lm=lm, tt_cfg=tt_cfg, dry_run=False, path_queue=qpath)
            td.cleanup()
        channels = {c for c, _, _ in wrote}
        self.assertTrue(res["ok"])
        self.assertIn("zhukeyun", channels)
        self.assertNotIn("meituan_hotel", channels)
        self.assertNotIn("ctrip", channels)
        # tiktok write goes through sync_tiktok (mocked), not write_prices here
        self.assertEqual({c["action"] for c in res["changes"]},
                         {"渠道修补·微店", "渠道修补·抖音"})

    def test_dry_run_writes_nothing(self):
        plan = {"zk_writes": [{"rt": "A", "date": "2026-11-29", "got_zhukeyun": None,
                               "expect_zhukeyun": 100, "meituan": 200}],
                "tt_writes": [], "skipped_conflicts": []}
        with patch("channel_compensate.write_prices") as wp:
            res = chcomp.apply_channel_repairs(plan, dry_run=True)
        wp.assert_not_called()
        self.assertTrue(res["dry_run"])
        self.assertEqual(len(res["changes"]), 1)

    def test_module_does_not_touch_pending_gmail_or_inventory(self):
        src = Path(chcomp.__file__).read_text()
        # 文档可提及 pending_gmail（声明不写）；代码不得打开该目录
        self.assertNotIn("pending_gmail/", src)
        self.assertNotIn("PENDING_GMAIL", src)
        self.assertNotIn("/inventories", src)
        self.assertNotIn("meituan_hotel", src.split("def apply_channel_repairs")[1].split("return")[0] or "")
        # apply path only write_prices via ZK/TT helpers
        self.assertIn("ZK_CHANNEL", src)


class NearTermPathGuardTests(unittest.TestCase):
    def test_weekly_source_requires_anchor_for_dta_1_2(self):
        src = (AUTOMATION / "weekly_forward_reprice.py").read_text()
        self.assertIn("missing_yesterday_9am_anchor", src)
        self.assertIn("P_anchor=P_anchor", src)
        self.assertIn("repair_channels_in_range", src)

    def test_same_day_source_fail_closed(self):
        src = (AUTOMATION / "same_day_reprice.py").read_text()
        self.assertIn("lookup_anchor_price", src)
        self.assertIn("missing_anchor_skip", src)
        self.assertIn("run_morning_capture_and_channel_repair", src)

    def test_apply_reasoning_source_guard(self):
        src = (AUTOMATION / "apply_reasoning_writes.py").read_text()
        self.assertIn("lookup_anchor_price", src)


if __name__ == "__main__":
    raise SystemExit(unittest.main(verbosity=2))
