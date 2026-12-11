#!/usr/bin/env python3
"""隔离回归：抖音=微店同价闸门。默认关闭时不写生产；开启时只写 tiktok=微店卖价。

不触网、不改生产 listing_map / 闸门文件 / last_* 报告、不发信。
"""
from __future__ import annotations

import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

AUTOMATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AUTOMATION))

import hostex_pricing_lib as hpl  # noqa: E402


ROOM_TYPES = [
    "电竞大床", "电竞双人", "电竞四人", "电竞单人",
    "豪华单人", "豪华浴缸", "商务大床", "商务双床",
]
PUBLIC_WRITE_SCRIPTS = [
    AUTOMATION / "same_day_reprice.py",
    AUTOMATION / "weekly_forward_reprice.py",
    AUTOMATION / "apply_reasoning_writes.py",
    AUTOMATION / "apply_confirmed_preview_writes.py",
]


def _cfg(enabled: bool) -> dict:
    return {
        "enabled": enabled,
        "channel_type": "tiktok",
        "listings": [
            {
                "room_type": rt,
                "room_type_id": 1001 + i,
                "channel_type": "tiktok",
                "listing_id": f"tt-{i}",
                "zhukeyun_listing_id": f"zk-{i}",
            }
            for i, rt in enumerate(ROOM_TYPES)
        ],
    }


class TiktokPriceSyncGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp.name) / "tiktok_price_sync.json"
        self.writes: list[tuple] = []
        self.orig_cfg_path = hpl.TT_SYNC_CONFIG_PATH
        self.orig_write = hpl.write_prices
        self.orig_fetch = hpl.fetch_calendar
        hpl.TT_SYNC_CONFIG_PATH = self.cfg_path

        def fake_write(channel_type, listing_id, ranges):
            self.writes.append((channel_type, listing_id, list(ranges)))
            return {"error_code": 200, "error_msg": "Done.", "request_id": "mock"}

        def fake_fetch(listings, start, end):
            out = []
            for x in listings:
                days = []
                # tests can set self.fetch_prices[(listing_id, date)]
                for ds, price in getattr(self, "fetch_days", {}).get(x["listing_id"], []):
                    days.append({"date": ds, "price": price})
                out.append({"listing_id": x["listing_id"], "channel_type": x.get("channel_type"), "calendar": days})
            return {"error_code": 200, "error_msg": "Done.", "data": {"listings": out}}

        hpl.write_prices = fake_write  # type: ignore
        hpl.fetch_calendar = fake_fetch  # type: ignore
        self.lm = [
            {"room_type": "电竞大床", "channel_type": "zhukeyun", "listing_id": "zk-0"},
            {"room_type": "电竞大床", "channel_type": "meituan_hotel", "listing_id": "mt-0"},
            {"room_type": "电竞大床", "channel_type": "ctrip", "listing_id": "ct-0"},
        ]

    def tearDown(self):
        hpl.TT_SYNC_CONFIG_PATH = self.orig_cfg_path
        hpl.write_prices = self.orig_write
        hpl.fetch_calendar = self.orig_fetch
        self.tmp.cleanup()

    def _write_cfg(self, enabled: bool):
        self.cfg_path.write_text(json.dumps(_cfg(enabled), ensure_ascii=False))

    def test_missing_config_is_disabled_and_writes_only_zhukeyun(self):
        # no config file
        if self.cfg_path.exists():
            self.cfg_path.unlink()
        self.fetch_days = {"zk-0": [("2026-11-14", 200)]}
        out = hpl.sync_zhukeyun_half(
            [("电竞大床", "2026-11-14", 400)],
            lm=self.lm, verify=True, dry_run=False, sleep_s=0,
        )
        self.assertTrue(out["ok"])
        chans = [c for c, _, _ in self.writes]
        self.assertEqual(chans, ["zhukeyun"])
        self.assertFalse(out["tiktok_sync"]["enabled"])
        self.assertTrue(out["tiktok_sync"]["skipped"])

    def test_enabled_false_does_not_write_tiktok(self):
        self._write_cfg(False)
        self.fetch_days = {"zk-0": [("2026-11-15", 150)]}
        out = hpl.sync_zhukeyun_half(
            [("电竞大床", "2026-11-15", 300)],
            lm=self.lm, verify=True, dry_run=False, sleep_s=0,
        )
        self.assertTrue(out["ok"])
        self.assertEqual([c for c, _, _ in self.writes], ["zhukeyun"])
        self.assertEqual(self.writes[0][2], [("2026-11-15", "2026-11-15", 150)])
        self.assertTrue(out["tiktok_sync"]["skipped"])
        self.assertFalse(out["tiktok_sync"]["enabled"])

    def test_string_true_or_one_is_not_enabled(self):
        cfg = _cfg(False)
        for val in ("true", "True", 1, "1", "yes"):
            self.writes.clear()
            cfg["enabled"] = val
            self.cfg_path.write_text(json.dumps(cfg))
            self.fetch_days = {"zk-0": [("2026-11-16", 111)]}
            out = hpl.sync_zhukeyun_half(
                [("电竞大床", "2026-11-16", 222)],
                lm=self.lm, verify=False, dry_run=False, sleep_s=0,
            )
            self.assertEqual([c for c, _, _ in self.writes], ["zhukeyun"], msg=repr(val))
            self.assertTrue(out["tiktok_sync"]["skipped"], msg=repr(val))

    def test_enabled_dry_run_plans_tiktok_but_writes_nothing(self):
        self._write_cfg(True)
        out = hpl.sync_zhukeyun_half(
            [("电竞大床", "2026-11-17", 420)],
            lm=self.lm, verify=True, dry_run=True, sleep_s=0,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(self.writes, [])
        tt = out["tiktok_sync"]
        self.assertTrue(tt["enabled"])
        self.assertTrue(tt["dry_run"])
        self.assertEqual(tt["n_cells"], 1)
        planned = tt["planned"][0]
        self.assertEqual(planned["listing_id"], "tt-0")
        self.assertEqual(planned["price_min"], 210)

    def test_enabled_write_uses_zhukeyun_price_not_meituan(self):
        self._write_cfg(True)
        self.fetch_days = {
            "zk-0": [("2026-11-18", 200), ("2026-11-19", 195)],
            "tt-0": [("2026-11-18", 200), ("2026-11-19", 195)],
        }
        out = hpl.sync_zhukeyun_half(
            [("电竞大床", "2026-11-18", 400), ("电竞大床", "2026-11-19", 390)],
            lm=self.lm, verify=True, dry_run=False, sleep_s=0,
        )
        self.assertTrue(out["ok"], msg=out.get("tiktok_sync"))
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(self.writes[0][0], "zhukeyun")
        self.assertEqual(self.writes[0][2], [("2026-11-18", "2026-11-18", 200), ("2026-11-19", "2026-11-19", 195)])
        # group_ranges will merge only equal consecutive prices; 200 then 195 -> two ranges? 
        # 200 and 195 are different so two ranges in one write_prices call
        self.assertEqual(self.writes[1][0], "tiktok")
        self.assertEqual(self.writes[1][1], "tt-0")
        prices = [p for _, _, p in self.writes[1][2]]
        self.assertNotIn(400, prices)
        self.assertNotIn(390, prices)
        self.assertEqual(self.writes[1][2], [("2026-11-18", "2026-11-18", 200), ("2026-11-19", "2026-11-19", 195)])
        self.assertFalse(out["tiktok_sync"]["skipped"])
        self.assertEqual(out["tiktok_sync"]["n_cells"], 2)

    def test_listings_ota_write_never_includes_tiktok(self):
        lm = self.lm + [{"room_type": "电竞大床", "channel_type": "tiktok", "listing_id": "tt-0"}]
        out = hpl.listings_ota_write(lm, "电竞大床")
        self.assertEqual({x["channel_type"] for x in out}, {"meituan_hotel", "ctrip"})

    def test_scoped_lock_treats_tiktok_as_weidian_price(self):
        lock = {
            "enabled": True,
            "expires_after_date": "2099-12-31",
            "check_in_start": "2026-11-09",
            "scope_room_types": ["商务大床"],
            "prices": {"商务大床": {"2026-11-14": 111}},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(lock, f)
            lock_path = Path(f.name)
        orig = hpl.SCOPED_LOCK_PATH
        try:
            hpl.SCOPED_LOCK_PATH = lock_path
            self.assertEqual(hpl.scoped_locked_price("商务大床", "2026-11-14", "zhukeyun"), 111)
            self.assertEqual(hpl.scoped_locked_price("商务大床", "2026-11-14", "tiktok"), 111)
            self.assertEqual(hpl.scoped_locked_price("商务大床", "2026-11-14", "meituan_hotel"), 222)
            self.assertEqual(hpl.scoped_locked_price("商务大床", "2026-11-14", "ctrip"), 222)
        finally:
            hpl.SCOPED_LOCK_PATH = orig
            lock_path.unlink(missing_ok=True)

    def test_production_gate_file_is_explicit_boolean_and_official_listings(self):
        prod = json.loads((AUTOMATION / "tiktok_price_sync.json").read_text())
        self.assertIsInstance(prod["enabled"], bool)
        self.assertEqual(prod.get("channel_type"), "tiktok")
        self.assertEqual(prod.get("channel_account_id"), 534156)
        self.assertEqual(len(prod["listings"]), 8)
        self.assertTrue(all(x["channel_type"] == "tiktok" for x in prod["listings"]))
        self.assertNotEqual(prod["listings"][0]["listing_id"], "27")
        self.assertNotIn("custom_channel_id", prod)

    def test_public_entrypoints_still_call_sync_zhukeyun_half(self):
        for path in PUBLIC_WRITE_SCRIPTS:
            src = path.read_text()
            self.assertIn("sync_zhukeyun_half", src, msg=path.name)
            # 生产脚本本身不应直接写 tiktok，统一走闸门函数
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    # write_prices(...) with a literal 'tiktok' would be unexpected
                    if isinstance(node.func, ast.Name) and node.func.id == "write_prices":
                        if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "tiktok":
                            self.fail(f"{path.name} calls write_prices('tiktok') directly")

    def test_tiktok_write_failure_marks_overall_not_ok(self):
        """微店已写成功时，抖音写失败必须整体 ok=false，并出现在 failures。"""
        self._write_cfg(True)
        orig = hpl.write_prices

        def flaky(channel_type, listing_id, ranges):
            self.writes.append((channel_type, listing_id, list(ranges)))
            if channel_type == "tiktok":
                return {"error_code": 400, "error_msg": "tiktok rejected", "request_id": "mock-fail"}
            return {"error_code": 200, "error_msg": "Done.", "request_id": "mock"}

        hpl.write_prices = flaky  # type: ignore
        self.fetch_days = {"zk-0": [("2026-11-18", 200)]}
        out = hpl.sync_zhukeyun_half(
            [("电竞大床", "2026-11-18", 400)],
            lm=self.lm, verify=False, dry_run=False, sleep_s=0,
        )
        self.assertFalse(out["ok"])
        self.assertEqual([c for c, _, _ in self.writes], ["zhukeyun", "tiktok"])
        self.assertTrue(any("tiktok_same:" in f for f in out["failures"]))
        self.assertFalse(out["tiktok_sync"]["ok"])
        # 微店写日志仍是成功，但不能把整笔说成成功
        self.assertTrue(any(e.get("ok") and e.get("channel_type") == "zhukeyun" for e in out["write_log"]))

    def test_tiktok_verify_mismatch_marks_overall_not_ok(self):
        self._write_cfg(True)
        self.fetch_days = {
            "zk-0": [("2026-11-18", 200)],
            "tt-0": [("2026-11-18", 400)],  # 误用美团全价，读回应对失败
        }
        out = hpl.sync_zhukeyun_half(
            [("电竞大床", "2026-11-18", 400)],
            lm=self.lm, verify=True, dry_run=False, sleep_s=0,
        )
        self.assertFalse(out["ok"])
        self.assertEqual(self.writes[1][2], [("2026-11-18", "2026-11-18", 200)])
        self.assertTrue(any("tiktok_verify:" in f for f in out["failures"]))
        self.assertIn("400", str(out["failures"]))
        self.assertIn("200", str(out["failures"]))
        self.assertFalse((out["tiktok_sync"].get("verify") or {}).get("ok"))

    def test_notify_mentions_tiktok_failure_not_only_weidian_ok(self):
        import notify as notify_mod
        body = notify_mod.format_email_body({
            "date": "2026-11-14",
            "mode": "scheduled",
            "ok": False,
            "changes": [{"rt": "电竞大床", "action": "UP", "P_cur": 400, "P_new": 420, "P_rule": 420, "P_reason": 420, "trigger_source": "定时"}],
            "zhukeyun_sync": {
                "ok": False,
                "n_cells": 1,
                "n_room_types": 1,
                "failures": ["tiktok_same:电竞大床/tt-0:tiktok rejected"],
                "verify": {"n_mismatch": 0},
                "tiktok_sync": {
                    "skipped": False,
                    "ok": False,
                    "n_cells": 1,
                    "n_room_types": 1,
                    "failures": ["电竞大床/tt-0:tiktok rejected"],
                    "verify": {"n_mismatch": 1},
                },
            },
            "failures": ["tiktok_same:电竞大床/tt-0:tiktok rejected"],
        })
        self.assertIn("抖音(tiktok)同价同步", body)
        self.assertIn("ok=False", body)
        self.assertIn("抖音同步失败", body)
        self.assertIn("tiktok rejected", body)


if __name__ == "__main__":
    unittest.main()
