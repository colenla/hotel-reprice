#!/usr/bin/env python3
"""Unit tests for the default direct-WS send path. All network is mocked; no live sends."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.gateway import load_gateway
from lib.notify import notify_safe
from lib.secrets import load_to_wxid
from lib.ws_send import send_ok, redact_ws_resp


def _ok_ws(**extra):
    res = {
        "ok": True,
        "via": "direct_ws",
        "host": "127.0.0.1",
        "port": 18080,
        "path": "/",
        "tls": False,
        "url": "ws://127.0.0.1:18080/",
        "handshake": "101 Switching Protocols",
        "init": {"success": True, "type": 1000},
        "init_ok": True,
        "send": {"type": 3001, "success": True},
        "content_len": 10,
    }
    res.update(extra)
    return res


class TestGatewayConfig(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.pop(k, None) for k in list(os.environ) if k.startswith("WECHAT_NOTIFY_WS") or k == "WECHAT_NOTIFY_GATEWAY_JSON"}

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith("WECHAT_NOTIFY_WS") or k == "WECHAT_NOTIFY_GATEWAY_JSON":
                os.environ.pop(k, None)
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v

    def test_default_is_plain_ws_18080(self):
        # Ignore any env; still allow packaged gateway.json defaults.
        gw = load_gateway()
        self.assertEqual(gw["host"], "127.0.0.1")
        self.assertEqual(gw["port"], 18080)
        self.assertEqual(gw["path"], "/")
        self.assertFalse(gw["tls"])
        self.assertEqual(gw["url"], "ws://127.0.0.1:18080/")

    def test_env_url_and_field_overrides(self):
        os.environ["WECHAT_NOTIFY_WS_URL"] = "wss://example.test:9443/chat"
        gw = load_gateway()
        self.assertEqual(gw["host"], "example.test")
        self.assertEqual(gw["port"], 9443)
        self.assertEqual(gw["path"], "/chat")
        self.assertTrue(gw["tls"])
        os.environ["WECHAT_NOTIFY_WS_HOST"] = "10.0.0.2"
        os.environ["WECHAT_NOTIFY_WS_PORT"] = "18081"
        os.environ["WECHAT_NOTIFY_WS_PATH"] = "v2"
        os.environ["WECHAT_NOTIFY_WS_TLS"] = "0"
        gw = load_gateway()
        self.assertEqual(gw["host"], "10.0.0.2")
        self.assertEqual(gw["port"], 18081)
        self.assertEqual(gw["path"], "/v2")
        self.assertFalse(gw["tls"])
        self.assertEqual(gw["url"], "ws://10.0.0.2:18081/v2")

    def test_config_file_override(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "gateway.json"
            path.write_text(json.dumps({"host": "192.0.2.1", "port": 9, "path": "/x", "tls": True}), encoding="utf-8")
            os.environ["WECHAT_NOTIFY_GATEWAY_JSON"] = str(path)
            gw = load_gateway()
            self.assertEqual(gw["host"], "192.0.2.1")
            self.assertEqual(gw["port"], 9)
            self.assertEqual(gw["path"], "/x")
            self.assertTrue(gw["tls"])
            self.assertEqual(gw["url"], "wss://192.0.2.1:9/x")


class TestSendHelpers(unittest.TestCase):
    def test_send_ok_and_redact_no_wxid(self):
        wid = load_to_wxid()
        self.assertTrue(send_ok({"success": True, "type": 3001}))
        self.assertTrue(send_ok({"type": 3001}))
        self.assertFalse(send_ok({"type": 3001, "error": "fail"}))
        red = redact_ws_resp({"type": 3001, "success": True, "to_wxid": wid, "content": "secret-body"})
        blob = json.dumps(red, ensure_ascii=False)
        self.assertNotIn(wid, blob)
        self.assertNotIn("to_wxid", red)
        self.assertNotIn("content", red)
        self.assertIn("to_wxid", red["_keys"])


class TestNotifySafeDirectWs(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.outbox = root / "outbox"
        self.failures = root / "failures"
        self.sent = root / "sent"
        self.staging = root / "staging"
        for d in (self.outbox, self.failures, self.sent, self.staging):
            d.mkdir()
        self._env = {
            "WECHAT_NOTIFY_PREPARE_ONLY": os.environ.pop("WECHAT_NOTIFY_PREPARE_ONLY", None),
            "WECHAT_NOTIFY_DRY_RUN": os.environ.pop("WECHAT_NOTIFY_DRY_RUN", None),
            "WECHAT_NOTIFY_DIRECT_WS": os.environ.pop("WECHAT_NOTIFY_DIRECT_WS", None),
            "WECHAT_NOTIFY_DELIVER_CMD": os.environ.pop("WECHAT_NOTIFY_DELIVER_CMD", None),
        }
        self.patches = [
            patch("lib.outbox.OUTBOX", self.outbox),
            patch("lib.outbox.FAILURES", self.failures),
            patch("lib.outbox.SENT", self.sent),
            patch("lib.prepare_ps1.STAGING", self.staging),
        ]
        for p in self.patches:
            p.start()
        self.event = {
            "kind": "new", "room_type": "豪华单人", "channel_type": "ctrip",
            "check_in": "2026-11-20", "check_out": "2026-11-21",
        }
        self.summary = {
            "mode": "on_order_live_gated",
            "kind": "new",
            "n_proposed": 1,
            "n_to_write": 0,
            "skipped": [{"P_proposed": 300, "P_live": 300, "skip_reason": "within_min_step_20"}],
            "protection_windows": [{"until": "2026-11-21T08:00:00+08:00"}],
            "write": {"posted": True, "n_ok": 0},
        }

    def tearDown(self):
        for p in self.patches:
            p.stop()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.td.cleanup()

    def _call(self, **kwargs):
        return notify_safe(
            kind="on_order",
            event=self.event,
            summary=self.summary,
            ctx={"P_after": 300, "P_before": 300},
            live=True,
            **kwargs,
        )

    def test_default_success_marks_sent_and_not_outbox(self):
        with patch("lib.ws_send.send_text", return_value=_ok_ws()) as mocked:
            res = self._call()
        mocked.assert_called_once()
        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("delivered"))
        self.assertEqual(res.get("deliver"), "direct_ws")
        nid = res["notify_id"]
        self.assertTrue((self.sent / f"{nid}.json").exists())
        self.assertFalse((self.outbox / f"{nid}.json").exists())
        rec = json.loads((self.sent / f"{nid}.json").read_text(encoding="utf-8"))
        blob = json.dumps(res, ensure_ascii=False) + json.dumps(rec, ensure_ascii=False)
        self.assertNotIn(load_to_wxid(), blob)
        self.assertNotIn("to_wxid", rec)
        # staging cleaned after success
        self.assertFalse((self.staging / nid).exists())

    def test_default_failure_leaves_outbox_and_logs_failure(self):
        fail = _ok_ws(ok=False, error="timeout")
        with patch("lib.ws_send.send_text", return_value=fail) as mocked:
            res = self._call()
        mocked.assert_called_once()
        self.assertFalse(res.get("ok"))
        self.assertFalse(res.get("delivered"))
        self.assertEqual(res.get("deliver"), "pending_agent_machine_shell")
        nid = res["notify_id"]
        self.assertTrue((self.outbox / f"{nid}.json").exists())
        self.assertFalse((self.sent / f"{nid}.json").exists())
        fails = list(self.failures.glob(f"*_{nid}.json"))
        self.assertTrue(fails)
        rec = json.loads(fails[0].read_text(encoding="utf-8"))
        pending = json.loads((self.outbox / f"{nid}.json").read_text(encoding="utf-8"))
        blob = json.dumps(res, ensure_ascii=False) + json.dumps(rec, ensure_ascii=False) + json.dumps(pending, ensure_ascii=False)
        self.assertNotIn(load_to_wxid(), blob)
        self.assertIn("direct_ws_failed", rec["reason"])
        self.assertEqual(pending["status"], "pending")
        self.assertGreaterEqual(int(pending.get("attempts") or 0), 1)

    def test_send_exception_is_caught_and_leaves_outbox(self):
        with patch("lib.ws_send.send_text", side_effect=RuntimeError("boom")):
            res = self._call()
        self.assertFalse(res.get("ok"))
        self.assertIn("direct_ws_exception", res.get("reason") or "")
        nid = res["notify_id"]
        self.assertTrue((self.outbox / f"{nid}.json").exists())
        self.assertTrue(list(self.failures.glob(f"*_{nid}.json")))

    def test_prepare_only_does_not_call_send(self):
        with patch("lib.ws_send.send_text") as mocked:
            res = self._call(prepare_only=True)
        mocked.assert_not_called()
        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("prepared"))
        self.assertEqual(res.get("deliver"), "pending_agent_machine_shell")
        nid = res["notify_id"]
        self.assertTrue((self.outbox / f"{nid}.json").exists())
        self.assertFalse((self.sent / f"{nid}.json").exists())


if __name__ == "__main__":
    unittest.main()
