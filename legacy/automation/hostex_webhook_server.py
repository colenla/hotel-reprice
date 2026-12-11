#!/usr/bin/env python3
"""Hostex reservation webhook receiver (localhost).

- POST /hostex-webhook: verify Hostex-Webhook-Secret-Token, answer 200 fast,
  async run same_day_reprice.py --on-order for reservation_created/updated only.
- Dedupes by event_id (rolling JSON store).
- Never logs secrets. On actual price change: queue Gmail (pending_gmail/) and
  try optional send hook; same_day_reprice already runs wechat via notify.py.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

AUTOMATION = Path(__file__).resolve().parent
REPRICE = AUTOMATION / "same_day_reprice.py"
def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else default

SECRET_PATH = _env_path("HOSTEX_WEBHOOK_SECRET_PATH", Path("config/secrets/hostex-webhook-secret"))
DEDUP_PATH = _env_path("HOSTEX_WEBHOOK_DEDUP_PATH", AUTOMATION / "hostex_webhook_dedup.json")
LOG_PATH = _env_path("HOSTEX_WEBHOOK_LOG", AUTOMATION / "logs" / "hostex_webhook.log")
PENDING_GMAIL = AUTOMATION / "pending_gmail"
REPORT_PATH = AUTOMATION / "last_same_day_report.json"
RELAY_STATE = _env_path("HOSTEX_WEBHOOK_RELAY_STATE", AUTOMATION / "hostex_webhook_relay.json")
EMAIL_TO = "operator@example.com"
LISTEN_HOST = os.environ.get("HOSTEX_WEBHOOK_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("HOSTEX_WEBHOOK_PORT", "8787"))
DEDUP_MAX = 500
ALLOWED_EVENTS = frozenset({"reservation_created", "reservation_updated"})
PATH_OK = "/hostex-webhook"

LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
PENDING_GMAIL.mkdir(parents=True, exist_ok=True)

_handlers = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
if sys.stdout.isatty():
    _handlers.append(logging.StreamHandler(sys.stdout))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=_handlers,
)
log = logging.getLogger("hostex_webhook")

_lock = threading.Lock()
_work_lock = threading.Lock()  # serialize reprice runs


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def load_secret() -> str:
    try:
        return SECRET_PATH.read_text().strip()
    except FileNotFoundError:
        return ""


def load_dedup() -> list[str]:
    if not DEDUP_PATH.exists():
        return []
    try:
        data = json.loads(DEDUP_PATH.read_text())
        ids = data.get("event_ids") if isinstance(data, dict) else data
        return [str(x) for x in (ids or [])]
    except Exception:
        return []


def remember_event(event_id: str) -> bool:
    """Return True if this is a NEW event (should process). Persist rolling window."""
    if not event_id:
        return True
    with _lock:
        ids = load_dedup()
        if event_id in ids:
            return False
        ids.append(event_id)
        ids = ids[-DEDUP_MAX:]
        DEDUP_PATH.write_text(
            json.dumps({"event_ids": ids, "updated": _now()}, ensure_ascii=False, indent=2)
        )
        return True


def build_email_subject(report: dict) -> str:
    changes = report.get("changes") or []
    date_s = report.get("date") or datetime.now().strftime("%Y-%m-%d")
    trigger = (report.get("notify") or {}).get("trigger") or "进单"
    if not changes:
        return f"{date_s} {trigger}改价 · 无变更"
    parts = []
    for c in changes[:3]:
        if not isinstance(c, dict):
            continue
        rt = c.get("rt") or "?"
        p_cur = c.get("P_cur", c.get("P_live"))
        p_new = c.get("P_new", c.get("P_reason", c.get("P")))
        if p_cur is not None and p_new is not None:
            parts.append(f"{rt} {p_cur}→{p_new}")
        else:
            parts.append(str(rt))
    more = f" 等{len(changes)}项" if len(changes) > 3 else ""
    body = "、".join(parts) if parts else f"{len(changes)}项"
    return f"{date_s} {trigger}改价 · {body}{more}"


def queue_gmail(report: dict) -> dict[str, Any]:
    """Queue Gmail payload for MCP flush (agent/parent CallDynamicTool send_email)."""
    notify = report.get("notify") or {}
    body = notify.get("email_body") or ""
    subject = notify.get("email_subject") or build_email_subject(report)
    changes = report.get("changes") or []
    if not changes:
        return {"ok": True, "skipped": True, "reason": "no_changes"}
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = PENDING_GMAIL / f"price_change_{ts}.json"
    payload = {
        "to": EMAIL_TO,
        "subject": subject,
        "body": body,
        "created": _now(),
        "report": str(REPORT_PATH),
        "policy": "auto_send_no_draft",
        "n_changes": len(changes),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    # Patch report notify for continuity with routine pattern
    try:
        if REPORT_PATH.exists():
            r = json.loads(REPORT_PATH.read_text())
            n = r.setdefault("notify", {})
            n["email_subject"] = subject
            n.setdefault("email_body", body)
            n["gmail"] = {
                "ok": False,
                "pending": True,
                "to": EMAIL_TO,
                "queue_file": str(path),
                "note": "flush via parent/agent user-Gmail send_email (permanent auto-send)",
            }
            REPORT_PATH.write_text(json.dumps(r, ensure_ascii=False, indent=2))
    except Exception as e:
        log.warning("patch report gmail pending failed: %s", e)
    # Optional external hook (e.g. agent wrapper): HOSTEX_GMAIL_SEND_CMD
    hook = os.environ.get("HOSTEX_GMAIL_SEND_CMD", "").strip()
    if hook:
        try:
            subprocess.Popen(
                hook,
                shell=True,
                cwd=str(AUTOMATION),
                env={**os.environ, "HOSTEX_PENDING_GMAIL": str(path)},
            )
        except Exception as e:
            log.warning("gmail hook spawn failed: %s", e)
    log.info("gmail queued path=%s subject=%s", path.name, subject[:80])
    return {"ok": True, "queued": str(path), "subject": subject}


def run_on_order(meta: dict) -> None:
    """Slow work: reprice then queue gmail if price changed."""
    with _work_lock:
        log.info(
            "reprice start event=%s event_id=%s reservation_code=%s",
            meta.get("event"),
            meta.get("event_id"),
            meta.get("reservation_code"),
        )
        t0 = time.time()
        try:
            if os.environ.get("HOSTEX_WEBHOOK_STUB_REPRICE") == "1":
                log.info("stub reprice; skip production same_day_reprice")
                return
            proc = subprocess.run(
                [sys.executable, str(REPRICE), "--on-order"],
                cwd=str(AUTOMATION),
                capture_output=True,
                text=True,
                timeout=180,
            )
            elapsed = round(time.time() - t0, 2)
            log.info(
                "reprice done rc=%s elapsed=%ss stdout_tail=%s",
                proc.returncode,
                elapsed,
                (proc.stdout or "")[-400:].replace("\n", " "),
            )
            if proc.stderr:
                log.info("reprice stderr_tail=%s", (proc.stderr or "")[-400:].replace("\n", " "))
        except Exception as e:
            log.exception("reprice failed: %s", e)
            return

        try:
            if not REPORT_PATH.exists():
                log.warning("no report at %s", REPORT_PATH)
                return
            report = json.loads(REPORT_PATH.read_text())
            changes = report.get("changes") or []
            empty = report.get("empty_change")
            log.info(
                "report ok=%s empty_change=%s n_changes=%s",
                report.get("ok"),
                empty,
                len(changes),
            )
            if changes and not empty:
                queue_gmail(report)
            else:
                log.info("no price change; skip gmail")
        except Exception as e:
            log.exception("post-reprice notify failed: %s", e)


class Handler(BaseHTTPRequestHandler):
    server_version = "HostexWebhook/1.0"

    def log_message(self, fmt: str, *args) -> None:
        # Avoid default stderr; go through our logger (no secrets in fmt)
        log.info("http " + (fmt % args))

    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/health", "/hostex-webhook/health"):
            self._send(200, {"ok": True, "ts": _now(), "service": "hostex_webhook"})
            return
        self._send(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != PATH_OK:
            self._send(404, {"ok": False, "error": "not_found"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        got = (self.headers.get("Hostex-Webhook-Secret-Token") or "").strip()
        expect = load_secret()
        if not expect or got != expect:
            log.warning("auth failed path=%s has_secret_file=%s", path, SECRET_PATH.exists())
            self._send(401, {"ok": False, "error": "unauthorized"})
            return

        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            payload = {}

        event = str(payload.get("event") or "")
        event_id = str(payload.get("event_id") or "")
        # Respond immediately (Hostex 5s budget)
        self._send(200, {"ok": True, "accepted": True, "event": event, "event_id": event_id})

        if event not in ALLOWED_EVENTS:
            log.info("ignore event=%s event_id=%s", event, event_id)
            return
        if not remember_event(event_id):
            log.info("dedupe skip event_id=%s", event_id)
            return

        meta = {
            "event": event,
            "event_id": event_id,
            "reservation_code": payload.get("reservation_code"),
            "stay_code": payload.get("stay_code"),
            "property_id": payload.get("property_id"),
            "timestamp": payload.get("timestamp"),
            "received": _now(),
        }
        threading.Thread(target=run_on_order, args=(meta,), daemon=True).start()


def main() -> int:
    # Write/refresh pid hint in relay state without wiping URL fields
    state: dict[str, Any] = {}
    if RELAY_STATE.exists():
        try:
            state = json.loads(RELAY_STATE.read_text())
        except Exception:
            state = {}
    state.update(
        {
            "server_host": LISTEN_HOST,
            "server_port": LISTEN_PORT,
            "server_pid": os.getpid(),
            "server_started": _now(),
            "path": PATH_OK,
            "events": sorted(ALLOWED_EVENTS),
        }
    )
    RELAY_STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2))

    httpd = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    log.info("listening on http://%s:%s%s", LISTEN_HOST, LISTEN_PORT, PATH_OK)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("shutdown")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
