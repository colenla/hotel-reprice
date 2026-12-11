#!/usr/bin/env python3
import importlib.util
import ssl
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

BIN = Path(__file__).resolve().parents[1] / "bin" / "order_monitor_readonly.py"
spec = importlib.util.spec_from_file_location("om", BIN)
om = importlib.util.module_from_spec(spec)
spec.loader.exec_module(om)


class TestTransientClassify(unittest.TestCase):
    def test_ssl_eof_transient(self):
        e = URLError(ssl.SSLEOFError(1, "UNEXPECTED_EOF_WHILE_READING"))
        self.assertTrue(om.is_transient_network_error(e))

    def test_auth_not_transient(self):
        self.assertFalse(om.is_transient_network_error(om.AuthError("auth")))

    def test_timeout_transient(self):
        self.assertTrue(om.is_transient_network_error(TimeoutError("timed out")))

    def test_reset_transient(self):
        self.assertTrue(om.is_transient_network_error(URLError(ConnectionResetError())))


class TestApiGetRetry(unittest.TestCase):
    def setUp(self):
        om._CALLS.clear()
        om._TOKEN = "test-token-not-real"
        om.USE_PROXY = False
        # force BASE direct for unit test
        om.BASE = om.BASE_DIRECT

    def tearDown(self):
        om.wipe()
        om._CALLS.clear()

    def test_retries_then_success(self):
        ok_body = b'{"error_code":200,"error_msg":"","data":{}}'
        calls = {"n": 0}

        class FakeResp:
            status = 200
            def read(self):
                return ok_body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_urlopen(req, context=None, timeout=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise URLError(ssl.SSLEOFError(1, "UNEXPECTED_EOF_WHILE_READING"))
            return FakeResp()

        with mock.patch.object(om, "urlopen", fake_urlopen), mock.patch("time.sleep", lambda s: None):
            out = om.api_get("/room_types", {"offset": 0, "limit": 1})
        self.assertEqual(out.get("error_code"), 200)
        self.assertEqual(calls["n"], 3)
        self.assertTrue(any(c.get("ok") for c in om._CALLS))

    def test_auth_fails_without_retry_loop_on_401(self):
        class FakeResp:
            status = 401
            def read(self):
                return b'{"error_code":401,"error_msg":"Invalid access token"}'
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with mock.patch.object(om, "urlopen", lambda *a, **k: FakeResp()), mock.patch("time.sleep", lambda s: None):
            with self.assertRaises(om.AuthError):
                om.api_get("/reservations")
        # only one attempt recorded as completed HTTP (auth not retried as network)
        http_calls = [c for c in om._CALLS if c.get("http_status") == 401]
        self.assertEqual(len(http_calls), 1)

    def test_exhausted_retries_raise_api_error(self):
        def always_fail(req, context=None, timeout=None):
            raise URLError(ssl.SSLEOFError(1, "UNEXPECTED_EOF_WHILE_READING"))

        with mock.patch.object(om, "urlopen", always_fail), mock.patch("time.sleep", lambda s: None):
            with self.assertRaises(om.ApiError):
                om.api_get("/properties")
        self.assertEqual(len(om._CALLS), om.NETWORK_RETRY_ATTEMPTS)

    def test_still_get_only(self):
        self.assertNotIn("/listings/prices", om.ALLOWED_PATHS)


if __name__ == "__main__":
    unittest.main()
