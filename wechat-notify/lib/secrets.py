"""Load Colen WeChat target. Never log or return to_wxid to callers that print."""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET_PATH = Path(os.environ.get("WECHAT_NOTIFY_TARGET_JSON", str(ROOT / "colen-target.json")))

_SECRET_KEYS = frozenset({"to_wxid", "wechat_id", "wxid", "openid", "token", "secret", "password"})


def target_path() -> Path:
    return TARGET_PATH


def load_public_meta() -> dict:
    """Public fields only (machine id, nickname). No to_wxid / wechat_id."""
    raw = json.loads(TARGET_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("target_not_object")
    out = {}
    for k in ("nickname", "machine", "api", "lookup", "first_test_sent_at"):
        if k in raw and k not in _SECRET_KEYS:
            out[k] = raw[k]
    return out


def load_to_wxid() -> str:
    """Return to_wxid for send only. Caller must not print/log it."""
    raw = json.loads(TARGET_PATH.read_text(encoding="utf-8"))
    wid = str(raw.get("to_wxid") or "").strip()
    if not wid:
        raise ValueError("missing_to_wxid")
    return wid


def redact_obj(obj):
    """Deep-redact secret-looking keys from structures before logging."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in _SECRET_KEYS or "wxid" in lk or lk.endswith("_id") and "machine" not in lk and lk not in {
                "decision_id", "event_id", "change_id", "msg_id", "msgid"
            }:
                # Keep event_id/change_id out of wechat body anyway; for logs redact wxid-like.
                if lk in _SECRET_KEYS or "wxid" in lk or lk in {"wechat_id"}:
                    out[k] = "***"
                    continue
            out[k] = redact_obj(v)
        return out
    if isinstance(obj, list):
        return [redact_obj(x) for x in obj]
    if isinstance(obj, str):
        # Never echo long opaque ids that look like wxid in free text logs — leave content as-is
        # (message body is Chinese user text). Secrets are structured fields only.
        return obj
    return obj


def assert_no_secret_leak(text: str) -> None:
    """Raise if known to_wxid appears in text (tests / pre-send checks)."""
    try:
        wid = load_to_wxid()
    except Exception:
        return
    if wid and wid in text:
        raise RuntimeError("secret_leak_detected")
