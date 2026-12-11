#!/usr/bin/env python3
"""隔离回归：促远落地后常规小时扫不得无故抬回。不触网、不写生产状态/报告。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

AUTOMATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AUTOMATION))

import far_lead_promo as flp  # noqa: E402
from hostex_pricing_lib import scoped_locked_price  # noqa: E402


def cell(ts, price, **extra):
    d = {"last_down_ts": ts, "last_price": price, "consecutive_downs": 1}
    d.update(extra)
    return d


class PromoGuardTests(unittest.TestCase):
    def setUp(self):
        self.now_0913 = datetime(2026, 11, 13, 9, 5, 32)
        self.landed_0813 = "2026-11-13 08:08:10"
        self.state_1113 = {"cells": {
            "2026-11-20|电竞大床": cell(self.landed_0813, 400, last_live=420),
            "2026-11-20|电竞双人": cell(self.landed_0813, 410, last_live=430),
            "2026-11-20|商务双床": cell(self.landed_0813, 280, last_live=300),
            "2026-11-20|豪华单人": cell(self.landed_0813, 280, last_live=300),
            "2026-11-20|豪华浴缸": cell(self.landed_0813, 460, last_live=480),
        }}
        self.now_0911 = datetime(2026, 11, 11, 9, 7, 37)
        self.state_1111 = {"cells": {
            "2026-11-18|电竞四人": cell("2026-11-11 08:04:41", 490),
            "2026-11-18|电竞双人": cell("2026-11-11 08:04:41", 400),
            "2026-11-18|电竞单人": cell("2026-11-11 08:04:41", 220),
        }}

    def test_1113_block_raise_while_live_still_promo(self):
        # 08:08 降完、09:05 想抬回（事故原貌：现价仍是促销价）
        for rt, live, target in (
            ("电竞大床", 400, 420),
            ("电竞双人", 410, 430),
            ("商务双床", 280, 300),
        ):
            g = flp.should_block_regular_write(
                rt=rt, ds="2026-11-20", live=live, p_target=target,
                rem=3, cap=3, state=self.state_1113, now=self.now_0913,
            )
            self.assertTrue(g["block"], msg=f"{rt}: {g}")

    def test_1113_already_reverted_align_only_no_redrop(self):
        # 现价已被抬回：对齐状态，禁止再降回 400 或改写
        live_price = {
            ("电竞大床", "2026-11-20"): 420,
            ("电竞双人", "2026-11-20"): 430,
            ("商务双床", "2026-11-20"): 300,
            ("豪华单人", "2026-11-20"): 280,  # 未被抬回
            ("豪华浴缸", "2026-11-20"): 460,
        }
        st = json.loads(json.dumps(self.state_1113))
        flp.align_promo_state_to_live(st, live_price, self.now_0913)
        c = st["cells"]
        self.assertTrue(c["2026-11-20|电竞大床"]["superseded"])
        self.assertEqual(c["2026-11-20|电竞大床"]["live_aligned"], 420)
        self.assertEqual(c["2026-11-20|电竞大床"]["landed_price"], 400)
        self.assertEqual(c["2026-11-20|电竞大床"]["landed_at"], self.landed_0813)
        self.assertFalse(c["2026-11-20|豪华单人"].get("superseded", False))

        # 已偏离：即使目标是促销价，也不回写
        g = flp.should_block_regular_write(
            rt="电竞大床", ds="2026-11-20", live=420, p_target=400,
            rem=3, cap=3, state=st, now=self.now_0913,
        )
        self.assertTrue(g["block"])
        # 也不抬到别的历史规则价
        g2 = flp.should_block_regular_write(
            rt="电竞大床", ds="2026-11-20", live=420, p_target=440,
            rem=3, cap=3, state=st, now=self.now_0913,
        )
        self.assertTrue(g2["block"])

    def test_1111_same_pattern(self):
        for rt, live, target in (
            ("电竞四人", 490, 510),
            ("电竞双人", 400, 420),
            ("电竞单人", 220, 240),
        ):
            g = flp.should_block_regular_write(
                rt=rt, ds="2026-11-18", live=live, p_target=target,
                rem=2, cap=2, state=self.state_1111, now=self.now_0911,
            )
            self.assertTrue(g["block"], msg=f"{rt}: {g}")

    def test_expired_allows_regular_raise(self):
        now = datetime(2026, 11, 14, 8, 8, 11)  # >24h after 11-13 08:08:10
        g = flp.should_block_regular_write(
            rt="电竞大床", ds="2026-11-20", live=400, p_target=420,
            rem=3, cap=3, state=self.state_1113, now=now,
        )
        self.assertFalse(g["block"])
        self.assertTrue(g["protection"]["expired"])

    def test_different_cell_not_blocked(self):
        g = flp.should_block_regular_write(
            rt="电竞大床", ds="2026-11-21", live=400, p_target=420,
            rem=3, cap=3, state=self.state_1113, now=self.now_0913,
        )
        self.assertFalse(g["block"])
        g2 = flp.should_block_regular_write(
            rt="豪华单人", ds="2026-11-20", live=300, p_target=320,
            rem=4, cap=4, state={"cells": {}}, now=self.now_0913,
        )
        self.assertFalse(g2["block"])

    def test_no_landing_negative(self):
        g = flp.should_block_regular_write(
            rt="电竞大床", ds="2026-11-20", live=400, p_target=420,
            rem=3, cap=3, state={"cells": {}}, now=self.now_0913,
        )
        self.assertFalse(g["block"])

    def test_scarcity_allows_up(self):
        g = flp.should_block_regular_write(
            rt="电竞大床", ds="2026-11-20", live=400, p_target=420,
            rem=0, cap=3, state=self.state_1113, now=self.now_0913,
        )
        self.assertFalse(g["block"])
        self.assertIn("稀缺", g["reason"])

    def test_safety_floor_allows_up(self):
        # 商务大床地板 300；保护中但现价跌破地板，允许抬到地板
        st = {"cells": {"2026-11-20|商务大床": cell(self.landed_0813, 280)}}
        # first confirm floor exists
        self.assertGreater(int(flp.SOFT_FLOOR_TODAY.get("商务大床") or 0), 0)
        floor = int(flp.SOFT_FLOOR_TODAY["商务大床"])
        g = flp.should_block_regular_write(
            rt="商务大床", ds="2026-11-20", live=floor - 40, p_target=floor,
            rem=3, cap=3, state=st, now=self.now_0913,
        )
        self.assertFalse(g["block"])
        self.assertIn("地板", g["reason"])

    def test_external_manual_change(self):
        st = {"cells": {"2026-11-20|电竞大床": cell(self.landed_0813, 400)}}
        # 人工改成 500
        flp.align_promo_state_to_live(st, {("电竞大床", "2026-11-20"): 500}, self.now_0913)
        self.assertTrue(st["cells"]["2026-11-20|电竞大床"]["superseded"])
        self.assertEqual(st["cells"]["2026-11-20|电竞大床"]["landed_price"], 400)
        # 不降回促销、不改回规则
        for target in (400, 420):
            g = flp.should_block_regular_write(
                rt="电竞大床", ds="2026-11-20", live=500, p_target=target,
                rem=3, cap=3, state=st, now=self.now_0913,
            )
            self.assertTrue(g["block"], msg=target)

    def test_landing_key_not_rolled(self):
        st = {"cells": {"2026-11-20|电竞大床": cell(self.landed_0813, 400)}}
        flp.migrate_landing_fields(st["cells"]["2026-11-20|电竞大床"])
        flp.align_promo_state_to_live(st, {("电竞大床", "2026-11-20"): 420}, self.now_0913)
        c = st["cells"]["2026-11-20|电竞大床"]
        self.assertEqual(c["landed_at"], self.landed_0813)
        self.assertEqual(c["landed_price"], 400)
        # 再对齐一次不得改写落地键
        flp.align_promo_state_to_live(st, {("电竞大床", "2026-11-20"): 430}, datetime(2026, 11, 13, 10, 0))
        self.assertEqual(c["landed_at"], self.landed_0813)
        self.assertEqual(c["landed_price"], 400)
        self.assertEqual(c["live_aligned"], 430)

    def test_atomic_save_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "far_promo_state.json"
            st = {"cells": {"2026-11-20|电竞大床": cell(self.landed_0813, 400)}, "version": 1}
            flp.save_state(st, path)
            self.assertTrue(path.exists())
            loaded = flp.load_state(path)
            self.assertEqual(loaded["cells"]["2026-11-20|电竞大床"]["last_price"], 400)
            # leftover tmp should not remain
            tmps = list(Path(td).glob("*.tmp"))
            self.assertEqual(tmps, [])

    def test_price_lock_still_in_force(self):
        # 11/9–16 八型锁仍有效，11/17 到期；本修复不得解除
        self.assertIsNotNone(scoped_locked_price("电竞大床", "2026-11-16"))
        self.assertIsNone(scoped_locked_price("电竞大床", "2026-11-17"))
        # 保护函数不绕过锁（锁在写层单独处理）
        locked = scoped_locked_price("商务大床", "2026-11-13")
        self.assertIsNotNone(locked)


class ExistingSelfcheck(unittest.TestCase):
    def test_legacy_selfcheck_still_ok(self):
        r = flp.selfcheck_unit()
        self.assertTrue(r["ok"], msg=json.dumps(r.get("fails"), ensure_ascii=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
