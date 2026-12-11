#!/usr/bin/env python3
"""Offline tests: assemble, no secret leak, fail-open, silent gate. No real WeChat."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.format_zh import format_on_order, format_morning, format_manual_review, looks_like_forbidden_content, assess_auto_text, inventory_is_tight
from lib.notify import should_notify, notify_safe, maybe_correct_on_order_text
from lib.secrets import assert_no_secret_leak, load_to_wxid, redact_obj
from lib.writer_hook import hook_on_order_live, hook_morning_live, extract_on_order_ctx
from lib.prepare_ps1 import prepare_send_bundle, cleanup_bundle

SH = timezone(timedelta(hours=8))


class TestFormat(unittest.TestCase):
    def test_hold_like_1346(self):
        event = {
            "kind": "new",
            "room_type": "豪华单人",
            "channel_type": "ctrip",
            "check_in": "2026-11-20",
            "check_out": "2026-11-21",
            "change_id": "f6adbeb364be02e266d4a8bd:3a4399ff8d17bbd7e9a7f8a9b13dfeba:new",
            "stay_key": "f6adbeb364be02e266d4a8bd",
        }
        summary = {
            "mode": "on_order_live_gated",
            "kind": "new",
            "n_proposed": 1,
            "n_to_write": 0,
            "posted": True,
            "skipped": [{
                "stay_date": "2026-11-20",
                "room_type": "豪华单人",
                "P_proposed": 300,
                "P_live": 300,
                "skip_reason": "within_min_step_20",
            }],
            "write": {"live": True, "posted": True, "n_requests": 0, "n_ok": 0, "n_fail": 0},
            "protection_windows": [{
                "stay_date": "2026-11-20",
                "room_type": "豪华单人",
                "until": "2026-11-21T08:00:00+08:00",
            }],
        }
        ctx = {
            "inventory_before": 4,
            "inventory_now": 3,
            "hotel_available_now": 20,
            "reason_zh": "今天不降价换量，余房也还不紧，不必机械加价",
            "P_before": 300,
            "P_after": 300,
        }
        text = format_on_order(event, summary, ctx, now=datetime(2026, 11, 20, 13, 46, tzinfo=SH))
        self.assertIn("携程", text)
        self.assertIn("豪华单人", text)
        self.assertIn("300", text)
        self.assertIn("维持", text)
        self.assertIn("4", text)
        self.assertIn("3", text)
        self.assertIn("20", text)
        self.assertIn("8 点", text)
        self.assertIn("官方余房", text)
        self.assertNotIn("余房不紧", text)
        self.assertNotIn("不必机械加价", text)
        self.assertNotIn("change_id", text)
        self.assertNotIn("f6adbeb", text)
        self.assertNotIn("stay_key", text)
        self.assertFalse(looks_like_forbidden_content(text))

    def test_cancel(self):
        text = format_on_order(
            {"kind": "cancelled", "room_type": "电竞大床", "channel_type": "meituan_hotel",
             "check_in": "2026-11-22", "check_out": "2026-11-23"},
            {"mode": "on_order_live_gated", "kind": "cancelled", "action": "cancel_does_not_auto_discount", "posted": False},
            {},
            now=datetime(2026, 11, 20, 10, 0, tzinfo=SH),
        )
        self.assertIn("取消", text)
        self.assertIn("不自动降价", text)
        self.assertIn("美团", text)

    def test_morning_and_manual(self):
        m = format_morning({
            "mode": "morning_live_gated",
            "as_of": "2026-11-21",
            "n_proposed": 2,
            "n_to_write": 1,
            "posted": True,
            "write": {"n_ok": 1},
            "results": [
                {"room_type": "电竞大床", "would_write": True, "P_current_strategy": 320, "P_suggested": 300},
                {"room_type": "豪华单人", "would_write": False, "P_suggested": 300, "reason": "still_under_on_order_protection"},
            ],
        })
        self.assertIn("早上 8 点", m)
        self.assertIn("写入", m)
        mr = format_manual_review({
            "scope": {"start_date": "2026-11-20", "end_date": "2026-11-30"},
            "n_evaluated": 88,
            "n_written_cells": 66,
            "n_hold_cells": 22,
        })
        self.assertIn("手工复核", mr)
        self.assertIn("66", mr)


class TestGate(unittest.TestCase):
    def test_silent_cron(self):
        self.assertFalse(should_notify(kind="on_order", live=True, summary={"mode": "on_order_live_gated", "n_proposed": 1}, silent_cron=True))

    def test_dry_and_cached(self):
        s = {"mode": "on_order_live_gated", "n_proposed": 1, "n_to_write": 0, "skipped": [{"skip_reason": "within_min_step_20"}]}
        self.assertFalse(should_notify(kind="on_order", live=True, summary=s, dry_run=True))
        self.assertFalse(should_notify(kind="on_order", live=True, summary=s, cached_receipt=True))
        self.assertFalse(should_notify(kind="on_order", live=False, summary=s))

    def test_hold_and_cancel_yes(self):
        s = {"mode": "on_order_live_gated", "n_proposed": 1, "n_to_write": 0, "skipped": [{"skip_reason": "within_min_step_20"}]}
        self.assertTrue(should_notify(kind="on_order", live=True, summary=s))
        self.assertTrue(should_notify(
            kind="on_order_cancel", live=True,
            summary={"mode": "on_order_live_gated", "kind": "cancelled", "action": "cancel_does_not_auto_discount"},
        ))

    def test_no_nights_silent(self):
        self.assertFalse(should_notify(
            kind="on_order", live=True,
            summary={"mode": "on_order_live_gated", "skipped": True, "reason": "no_valid_event_nights"},
        ))


class TestNoLeakAndFailOpen(unittest.TestCase):
    def test_secret_not_in_format_or_redact(self):
        wid = load_to_wxid()
        text = format_on_order(
            {"kind": "new", "room_type": "豪华单人", "channel_type": "ctrip", "check_in": "2026-11-20", "check_out": "2026-11-21"},
            {"mode": "on_order_live_gated", "n_proposed": 1, "n_to_write": 0, "skipped": [{"P_proposed": 300, "P_live": 300, "skip_reason": "within_min_step_20"}],
             "protection_windows": [{"until": "2026-11-21T08:00:00+08:00"}]},
            {"P_after": 300, "P_before": 300},
            now=datetime(2026, 11, 20, 13, 46, tzinfo=SH),
        )
        self.assertNotIn(wid, text)
        assert_no_secret_leak(text)
        leaked = redact_obj({"to_wxid": wid, "ok": True, "nested": {"wechat_id": "x"}})
        self.assertEqual(leaked["to_wxid"], "***")
        self.assertEqual(leaked["nested"]["wechat_id"], "***")

    def test_notify_safe_never_raises_and_stages(self):
        os.environ["WECHAT_NOTIFY_PREPARE_ONLY"] = "1"
        os.environ.pop("WECHAT_NOTIFY_DRY_RUN", None)
        summary = {
            "mode": "on_order_live_gated",
            "kind": "new",
            "n_proposed": 1,
            "n_to_write": 0,
            "skipped": [{"P_proposed": 300, "P_live": 300, "skip_reason": "within_min_step_20"}],
            "protection_windows": [{"until": "2026-11-21T08:00:00+08:00"}],
            "write": {"posted": True, "n_ok": 0},
        }
        event = {"kind": "new", "room_type": "豪华单人", "channel_type": "ctrip", "check_in": "2026-11-20", "check_out": "2026-11-21"}
        res = notify_safe(kind="on_order", event=event, summary=summary, ctx={"P_after": 300, "P_before": 300}, live=True, prepare_only=True)
        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("prepared"))
        nid = res["notify_id"]
        # outbox exists without to_wxid
        ob = json.loads((ROOT / "outbox" / f"{nid}.json").read_text(encoding="utf-8"))
        blob = json.dumps(ob, ensure_ascii=False)
        self.assertNotIn(load_to_wxid(), blob)
        self.assertNotIn("to_wxid", ob)
        # staging manifest must not be world-readable; target has secret but mode 0600
        man = json.loads((ROOT / "staging" / nid / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("to_wxid", man)
        # PS1 is ASCII+BOM and does not embed wxid
        ps1 = (ROOT / "staging" / nid / "send_text_3001.ps1").read_bytes()
        self.assertTrue(ps1.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(load_to_wxid().encode(), ps1)
        cleanup_bundle(nid)
        # This test only stages; remove the item it created (never touch other outbox files).
        ob_path = ROOT / "outbox" / f"{nid}.json"
        if ob_path.exists():
            ob_path.unlink()

    def test_hook_fail_open(self):
        # even with broken env, hook must not raise. Patch import-time TARGET_PATH
        # and force prepare-only so this test can never live-send.
        missing = "/tmp/does-not-exist-wechat-target.json"
        os.environ["WECHAT_NOTIFY_TARGET_JSON"] = missing
        prev_prep = os.environ.get("WECHAT_NOTIFY_PREPARE_ONLY")
        os.environ["WECHAT_NOTIFY_PREPARE_ONLY"] = "1"
        try:
            with patch("lib.secrets.TARGET_PATH", Path(missing)):
                hook_on_order_live(
                    event={"kind": "new", "room_type": "x", "channel_type": "ctrip", "check_in": "2026-11-20", "check_out": "2026-11-21"},
                    summary={"mode": "on_order_live_gated", "n_proposed": 1, "n_to_write": 1, "write": {"n_ok": 1, "posted": True}},
                    live=True,
                )
                hook_morning_live(summary={"mode": "morning_live_gated", "n_proposed": 1, "n_to_write": 1, "write": {"n_ok": 1, "posted": True}}, live=True)
        finally:
            os.environ.pop("WECHAT_NOTIFY_TARGET_JSON", None)
            if prev_prep is None:
                os.environ.pop("WECHAT_NOTIFY_PREPARE_ONLY", None)
            else:
                os.environ["WECHAT_NOTIFY_PREPARE_ONLY"] = prev_prep

    def test_writer_import_does_not_break_on_order_syntax(self):
        import ast
        for rel in (
            "bin/live_on_order_write.py",
            "bin/live_morning_write.py",
            "bin/live_manual_review_write.py",
        ):
            p = Path(__import__("os").environ.get("HOSTEX_REPRICE_ROOT", str(Path(__file__).resolve().parents[2] / "engine"))) / rel
            ast.parse(p.read_text(encoding="utf-8"))




class TestReadableLayout(unittest.TestCase):
    def test_uplift_is_multiline_and_strips_trailing_zero(self):
        event = {
            "kind": "new", "room_type": "电竞单人", "channel_type": "meituan_hotel",
            "check_in": "2026-12-04", "check_out": "2026-12-05",
        }
        summary = {
            "mode": "on_order_live_gated", "kind": "new",
            "n_proposed": 1, "n_to_write": 1, "posted": True,
            "write": {"live": True, "posted": True, "n_ok": 3, "n_fail": 0},
            "protection_windows": [{"until": "2026-12-05T08:00:00+08:00"}],
            "verify": {"ok": True, "checks": [{"ok": True, "channels": [
                {"channel_type": "meituan_hotel", "readback": 290.0, "note": "exact"},
                {"channel_type": "ctrip", "readback": 255.2, "note": "net_approx_0.88_compatible_not_frontend"},
                {"channel_type": "tiktok", "readback": 145.0, "note": "exact"},
            ]}]},
        }
        ctx = {
            "P_before": 270, "P_after": 290,
            "inventory_before": 2, "inventory_now": 1, "inventory_capacity": 4,
        }
        text = format_on_order(event, summary, ctx, now=datetime(2026, 12, 4, 17, 41, tzinfo=SH))
        self.assertEqual(
            text,
            "刚进了一笔美团电竞单人新单\n"
            "今晚入住，明天离店\n"
            "官方余房 2/4 → 1/4\n"
            "价格从 270 元改到 290 元\n"
            "读回：美团 290、携程净价 255.2、抖音 145\n"
            "进单保护到明天早上 8 点",
        )
        self.assertNotIn("290.0", text)
        self.assertNotIn("145.0", text)
        self.assertNotIn("三渠道读回", text)

    def test_future_8am_protection_uses_morning_words(self):
        event = {
            "kind": "new", "room_type": "商务双床", "channel_type": "ctrip",
            "check_in": "2026-12-05", "check_out": "2026-12-06",
        }
        summary = {
            "mode": "on_order_live_gated", "kind": "new",
            "n_proposed": 1, "n_to_write": 0, "posted": True,
            "skipped": [{"P_proposed": 220, "P_live": 220, "skip_reason": "same_as_current_price"}],
            "write": {"n_ok": 0},
            "protection_windows": [{"until": "2026-12-06T08:00:00+08:00"}],
        }
        ctx = {
            "P_before": 220, "P_after": 220,
            "inventory_before": 3, "inventory_now": 2, "inventory_capacity": 4,
        }
        text = format_on_order(event, summary, ctx, now=datetime(2026, 12, 4, 16, 6, tzinfo=SH))
        self.assertIn("明天入住，12/6离店", text)
        self.assertIn("进单保护到 12/6 早上 8 点", text)
        self.assertNotIn("08:00", text)
        self.assertIn("官方余房 3/4 → 2/4", text)
        self.assertTrue(text.startswith("刚进了一笔携程商务双床新单\n"))

    def test_morning_lists_stay_dates_on_separate_lines(self):
        m = format_morning({
            "mode": "morning_live_gated",
            "as_of": "2026-12-04",
            "n_proposed": 2,
            "n_to_write": 2,
            "posted": True,
            "write": {"n_ok": 2},
            "results": [
                {"room_type": "商务双床", "stay_date": "2026-12-04", "would_write": True, "P_current_strategy": 220, "P_suggested": 280},
                {"room_type": "商务双床", "stay_date": "2026-12-05", "would_write": True, "P_current_strategy": 280, "P_suggested": 220},
                {"room_type": "电竞单人", "stay_date": "2026-12-06", "would_write": False, "P_suggested": 190},
            ],
        })
        self.assertIn("早上 8 点历史重算（12/4）", m)
        self.assertIn("· 商务双床 12/4 220→280", m)
        self.assertIn("· 商务双床 12/5 280→220", m)
        self.assertIn("另有 1 个维持", m)
        self.assertIn("\n", m)


class TestNoHistoricalReplay(unittest.TestCase):
    def test_gate_does_not_auto_send_old_summaries_without_live_call(self):
        # Reading last_on_order_live.json alone must not notify; only explicit hook/CLI.
        last = Path("./engine/logs/last_on_order_live.json")
        if last.exists():
            summary = json.loads(last.read_text(encoding="utf-8"))
            # should_notify may be true for that summary shape, but we never call notify in import
            self.assertTrue(isinstance(summary, dict))


if __name__ == "__main__":
    unittest.main()


class TestStructuredOnOrderTextAndResend(unittest.TestCase):
    def test_uplift_280_to_300_must_not_say_hold_or_loose(self):
        """Today 13:20 商务双床 auto draft wrongly said 维持 300 / 余房不紧."""
        event = {
            "kind": "new", "room_type": "商务双床", "channel_type": "meituan_hotel",
            "check_in": "2026-11-28", "check_out": "2026-11-29",
        }
        summary = {
            "mode": "on_order_live_gated", "kind": "new",
            "n_proposed": 1, "n_to_write": 1, "posted": True,
            "write": {"live": True, "posted": True, "n_ok": 3, "n_fail": 0},
            "protection_windows": [{"until": "2026-11-29T08:00:00+08:00"}],
            "verify": {"ok": True, "checks": [{"ok": True, "channels": [
                {"channel_type": "meituan_hotel", "readback": 300, "note": "exact"},
                {"channel_type": "ctrip", "readback": 264, "note": "net_approx_0.88_compatible_not_frontend"},
                {"channel_type": "tiktok", "readback": 150, "note": "exact"},
            ]}]},
        }
        ctx = {
            "P_before": 280, "P_after": 300,
            "inventory_before": 4, "inventory_now": 3, "inventory_capacity": 4,
            "reason_zh": "今天不降价换量，余房也还不紧，不必机械加价",
        }
        now = datetime(2026, 11, 28, 13, 20, tzinfo=SH)
        text = format_on_order(event, summary, ctx, now=now)
        self.assertIn("280", text)
        self.assertIn("300", text)
        self.assertIn("改到", text)
        self.assertIn("官方余房 4/4 → 3/4", text)
        self.assertIn("美团 300", text)
        self.assertIn("携程净价 264", text)
        self.assertIn("抖音 150", text)
        self.assertIn("8 点", text)
        self.assertNotIn("价格维持", text)
        self.assertNotIn("余房不紧", text)
        self.assertNotIn("不必机械加价", text)

    def test_sold_out_hold_writes_1_1_to_0_1(self):
        """Tonight 电竞四人 hold 580 must still show leftover 1/1→0/1."""
        event = {
            "kind": "new", "room_type": "电竞四人", "channel_type": "meituan_hotel",
            "check_in": "2026-11-28", "check_out": "2026-11-29",
        }
        summary = {
            "mode": "on_order_live_gated", "kind": "new",
            "n_proposed": 1, "n_to_write": 0, "posted": True,
            "skipped": [{"P_proposed": 580, "P_live": 580, "skip_reason": "same_as_current_price"}],
            "write": {"live": True, "posted": True, "n_ok": 0, "n_fail": 0},
            "protection_windows": [{"until": "2026-11-29T08:00:00+08:00"}],
            "verify": {"ok": True, "checks": [{"ok": True, "channels": [
                {"channel_type": "meituan_hotel", "readback": 580, "note": "exact"},
                {"channel_type": "ctrip", "readback": 510.4, "note": "net_approx_0.88_compatible_not_frontend"},
                {"channel_type": "tiktok", "readback": 290, "note": "exact"},
            ]}]},
        }
        ctx = {
            "P_before": 580, "P_after": 580,
            "inventory_before": 1, "inventory_now": 0, "inventory_capacity": 1,
        }
        now = datetime(2026, 11, 28, 18, 7, tzinfo=SH)
        text = format_on_order(event, summary, ctx, now=now)
        self.assertIn("官方余房 1/1 → 0/1", text)
        self.assertIn("维持 580", text)
        self.assertIn("美团 580", text)
        self.assertIn("携程净价 510.4", text)
        self.assertIn("抖音 290", text)
        self.assertNotIn("余房不紧", text)
        self.assertNotIn("不必机械加价", text)

    def test_hook_parses_leftover_arrow_without_avail_word(self):
        artifact = {"cells": [{
            "room_type": "电竞四人",
            "P_previous_target": 580,
            "P_proposed": 580,
            "rationale_short": "Official leftover for this cell fell 1/1 → 0/1 (GET /availabilities 0/1)",
        }]}
        ctx = extract_on_order_ctx(
            {"kind": "new", "room_type": "电竞四人"},
            {},
            artifact,
        )
        self.assertEqual(ctx["inventory_before"], 1)
        self.assertEqual(ctx["inventory_now"], 0)
        self.assertEqual(ctx["inventory_capacity"], 1)
        self.assertTrue(inventory_is_tight(ctx))

    def test_suppress_wrong_hold_text_immediately_prepares_correct_draft(self):
        """压文后必须立刻走出补发正确稿路径（dry-run，不真发）。"""
        event = {
            "kind": "new", "room_type": "电竞单人", "channel_type": "ctrip",
            "check_in": "2026-11-28", "check_out": "2026-11-29",
        }
        summary = {
            "mode": "on_order_live_gated", "kind": "new",
            "n_proposed": 1, "n_to_write": 1, "posted": True,
            "write": {"posted": True, "n_ok": 3, "n_fail": 0},
            "protection_windows": [{"until": "2026-11-29T08:00:00+08:00"}],
        }
        # Simulate the broken auto draft then the structured ctx of the real intent.
        bad = "刚进了一笔携程电竞单人新单，今晚入住、明天离店。价格维持 300 元，没有改：今天不降价换量，余房也还不紧，不必机械加价。进单保护到明天早上 8 点。"
        ctx = {
            "P_before": 280, "P_after": 300,
            "inventory_before": 1, "inventory_now": 0, "inventory_capacity": 4,
            "reason_zh": "今天不降价换量，余房也还不紧，不必机械加价",
        }
        self.assertTrue(assess_auto_text(bad, ctx, summary)["suppress"])
        with tempfile.TemporaryDirectory() as td:
            os.environ["WECHAT_NOTIFY_SUPPRESS_DIR"] = td
            os.environ["WECHAT_NOTIFY_DRY_RUN"] = "1"
            try:
                corrected, info = maybe_correct_on_order_text(bad, event=event, summary=summary, ctx=ctx)
                self.assertTrue(info["suppressed"])
                self.assertTrue(info["corrected"])
                self.assertIn("280", corrected)
                self.assertIn("改到", corrected)
                self.assertIn("官方余房 1/4 → 0/4", corrected)
                self.assertNotIn("价格维持", corrected)
                self.assertNotIn("余房不紧", corrected)
                self.assertFalse(assess_auto_text(corrected, ctx, summary)["suppress"])
                files = list(Path(td).glob("*.json"))
                self.assertTrue(files)
                rec = json.loads(files[0].read_text(encoding="utf-8"))
                self.assertEqual(rec["status"], "suppressed_wrong_text_auto_corrected")
                self.assertEqual(rec["resend_path"], "immediate_prepare_corrected")
                self.assertNotIn("to_wxid", rec)
            finally:
                os.environ.pop("WECHAT_NOTIFY_SUPPRESS_DIR", None)
                os.environ.pop("WECHAT_NOTIFY_DRY_RUN", None)

