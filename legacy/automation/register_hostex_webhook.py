#!/usr/bin/env python3
"""Register (or replace) Hostex webhook for reservation_created/updated.

Saves secret_token once to config/secrets/hostex-webhook-secret.
Does not print the secret.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

API = "https://api.hostex.io/v3"
TOKEN_FILE = Path("config/secrets/hostex-access-token")
SECRET_FILE = Path("config/secrets/hostex-webhook-secret")
STATE = Path(__file__).resolve().parent / "hostex_webhook_relay.json"
EVENTS = ["reservation_created", "reservation_updated"]


def curl_json(method: str, url: str, body: dict | None = None) -> dict:
    token = TOKEN_FILE.read_text().strip()
    cmd = [
        "curl", "-sS", "-X", method, url,
        "-H", f"Hostex-Access-Token: {token}",
        "-H", "Content-Type: application/json",
    ]
    tmp = Path("/tmp/hostex_webhook_body.json")
    if body is not None:
        tmp.write_text(json.dumps(body, ensure_ascii=False))
        cmd += ["-d", f"@{tmp}"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"curl failed: {r.stderr[:300]}")
    try:
        return json.loads(r.stdout or "{}")
    except Exception as e:
        raise RuntimeError(f"bad json: {e} stdout={r.stdout[:300]}") from e


def list_webhooks() -> list[dict]:
    resp = curl_json("GET", f"{API}/webhooks")
    if resp.get("error_code") != 200:
        raise RuntimeError(f"list failed: {resp}")
    data = resp.get("data") or {}
    wh = data.get("webhooks") if isinstance(data, dict) else data
    return list(wh or [])


def delete_webhook(wid: int | str) -> None:
    resp = curl_json("DELETE", f"{API}/webhooks/{wid}")
    if resp.get("error_code") != 200:
        raise RuntimeError(f"delete {wid} failed: {resp}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="Full public HTTPS webhook URL")
    ap.add_argument("--keep-others", action="store_true", help="Do not delete existing webhooks")
    args = ap.parse_args()
    url = args.url.strip()
    if not url.startswith("https://"):
        print("url must be https://", file=sys.stderr)
        return 2

    existing = list_webhooks()
    deleted = []
    if not args.keep_others:
        for w in existing:
            wid = w.get("id")
            if wid is None:
                continue
            # Prefer deleting ones that look like ours / all manageable
            delete_webhook(wid)
            deleted.append(wid)

    resp = curl_json(
        "POST",
        f"{API}/webhooks",
        {"url": url, "events": EVENTS},
    )
    if resp.get("error_code") != 200:
        print(json.dumps({"ok": False, "error": resp}, ensure_ascii=False), file=sys.stderr)
        return 1
    data = resp.get("data") or {}
    wid = data.get("id")
    secret = data.get("secret_token") or ""
    if not wid or not secret:
        print(json.dumps({"ok": False, "error": "missing id/secret in create response"}, ensure_ascii=False), file=sys.stderr)
        return 1

    SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    SECRET_FILE.write_text(secret)
    SECRET_FILE.chmod(0o600)

    after = list_webhooks()
    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text())
        except Exception:
            state = {}
    state.update({
        "hostex_webhook_id": wid,
        "webhook_url": url,
        "events": EVENTS,
        "deleted_ids": deleted,
        "registered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "confirmed_webhooks": [
            {k: w.get(k) for k in ("id", "url", "events") if k in w}
            for w in after
        ],
    })
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2))

    # Safe summary — never print secret
    print(json.dumps({
        "ok": True,
        "hostex_webhook_id": wid,
        "url": url,
        "events": EVENTS,
        "deleted_ids": deleted,
        "n_after": len(after),
        "secret_saved": str(SECRET_FILE),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
