#!/usr/bin/env python3
"""隔离测试 webhook 鉴权/去重/健康检查。使用临时目录与桩，不触发真实改价或邮件。"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

AUTOMATION = Path(__file__).resolve().parents[1]
SERVER = AUTOMATION / "hostex_webhook_server.py"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_json(method: str, url: str, body=None, headers=None, timeout=3):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw or "{}")
        except Exception:
            parsed = {"raw": raw}
        return e.code, parsed


class IsolatedWebhookTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.secret = "test-secret-not-production"
        self.secret_path = root / "secret"
        self.secret_path.write_text(self.secret)
        self.dedup_path = root / "dedup.json"
        self.relay_path = root / "relay.json"
        self.log_path = root / "server.log"
        self.port = _free_port()
        env = os.environ.copy()
        env["HOSTEX_WEBHOOK_HOST"] = "127.0.0.1"
        env["HOSTEX_WEBHOOK_PORT"] = str(self.port)
        env["HOSTEX_WEBHOOK_SECRET_PATH"] = str(self.secret_path)
        env["HOSTEX_WEBHOOK_DEDUP_PATH"] = str(self.dedup_path)
        env["HOSTEX_WEBHOOK_RELAY_STATE"] = str(self.relay_path)
        env["HOSTEX_WEBHOOK_LOG"] = str(self.log_path)
        env["HOSTEX_WEBHOOK_STUB_REPRICE"] = "1"
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            cwd=str(AUTOMATION),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        url = f"http://127.0.0.1:{self.port}"
        for _ in range(40):
            try:
                code, _ = http_json("GET", url + "/health")
                if code == 200:
                    break
            except Exception:
                time.sleep(0.05)
        else:
            self.proc.kill()
            raise RuntimeError(f"test server did not start; log={self.log_path.read_text() if self.log_path.exists() else 'none'}")

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.td.cleanup()

    def test_health(self):
        code, body = http_json("GET", f"http://127.0.0.1:{self.port}/health")
        self.assertEqual(code, 200)
        self.assertTrue(body.get("ok"))

    def test_unauthorized_no_reprice(self):
        code, body = http_json(
            "POST",
            f"http://127.0.0.1:{self.port}/hostex-webhook",
            {"event": "reservation_created", "event_id": "should-not-run"},
            headers={"Hostex-Webhook-Secret-Token": "wrong"},
        )
        self.assertEqual(code, 401)
        self.assertFalse(self.dedup_path.exists())

    def test_unknown_event_accepted_no_dedup_need(self):
        code, body = http_json(
            "POST",
            f"http://127.0.0.1:{self.port}/hostex-webhook",
            {"event": "ping_health", "event_id": "evt-ping-1"},
            headers={"Hostex-Webhook-Secret-Token": self.secret},
        )
        self.assertEqual(code, 200)
        self.assertTrue(body.get("accepted"))

    def test_dedup_with_stub(self):
        payload = {"event": "reservation_created", "event_id": "evt-dup-1", "reservation_code": "TEST-ISOLATED"}
        headers = {"Hostex-Webhook-Secret-Token": self.secret}
        code1, _ = http_json("POST", f"http://127.0.0.1:{self.port}/hostex-webhook", payload, headers=headers)
        self.assertEqual(code1, 200)
        time.sleep(0.2)
        code2, _ = http_json("POST", f"http://127.0.0.1:{self.port}/hostex-webhook", payload, headers=headers)
        self.assertEqual(code2, 200)
        time.sleep(0.1)
        data = json.loads(self.dedup_path.read_text())
        self.assertEqual(data["event_ids"].count("evt-dup-1"), 1)
        log = self.log_path.read_text()
        self.assertIn("stub reprice", log)
        self.assertIn("skip production", log)
        self.assertIn("dedupe skip", log)
        self.assertNotIn("reprice done", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
