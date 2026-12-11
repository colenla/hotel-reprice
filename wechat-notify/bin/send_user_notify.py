#!/usr/bin/env python3
"""Prepare / record / send Colen WeChat notifies for reprice outcomes.

Default delivery is a direct WebSocket send from the box to
ws://127.0.0.1:18080/ (plain WS, no TLS; override via gateway.json or
WECHAT_NOTIFY_WS_*). This CLI:
  1) formats Chinese text (no secrets/ids/PII)
  2) enqueues durable outbox + stages UTF-8 BOM PS1 (fallback)
  3) attempts direct WS delivery of this new item only (never flushes outbox)
  4) prints a redacted status (and a CopyFromBox plan only if still pending)

On success the item is moved to sent/. On failure it stays in outbox/ and a
sanitized record is written to failures/. --ack / --list-failures still work.
Failures never affect writers when used via notify_safe.

Examples:
  python3 send_user_notify.py --kind on_order --event-json E --summary-json S
  python3 send_user_notify.py --kind morning --summary-json S
  python3 send_user_notify.py --kind manual_review --summary-json S
  python3 send_user_notify.py --text-file msg.txt
  python3 send_user_notify.py --ack --notify-id ID --ok 1
  python3 send_user_notify.py --list-failures
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.notify import failures_for_parent, notify_safe, should_notify  # noqa: E402
from lib.outbox import list_pending, mark_failure, mark_sent  # noqa: E402
from lib.prepare_ps1 import cleanup_bundle  # noqa: E402
from lib.secrets import redact_obj  # noqa: E402


def _load(path: str | None):
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", choices=["on_order", "on_order_cancel", "morning", "manual_review", "raw"])
    ap.add_argument("--event-json")
    ap.add_argument("--summary-json")
    ap.add_argument("--ctx-json")
    ap.add_argument("--text-file")
    ap.add_argument("--text")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="bypass should_notify gate")
    ap.add_argument("--live", action="store_true", default=True)
    ap.add_argument("--ack", action="store_true")
    ap.add_argument("--notify-id")
    ap.add_argument("--ok", type=int, choices=[0, 1])
    ap.add_argument("--ack-error")
    ap.add_argument("--list-pending", action="store_true")
    ap.add_argument("--list-failures", action="store_true")
    ap.add_argument("--cleanup-staging", action="store_true")
    ap.add_argument("--prepare-only", action="store_true", help="stage only; do not attempt direct WS send")
    args = ap.parse_args(argv)

    if args.list_pending:
        print(json.dumps(list_pending(), ensure_ascii=False, indent=2))
        return 0
    if args.list_failures:
        print(json.dumps(failures_for_parent(20), ensure_ascii=False, indent=2))
        return 0
    if args.ack:
        if not args.notify_id:
            print(json.dumps({"error": "notify_id_required"}, ensure_ascii=False), file=sys.stderr)
            return 2
        if args.ok == 1:
            mark_sent(args.notify_id, {"acked": True})
            if args.cleanup_staging:
                cleanup_bundle(args.notify_id)
            print(json.dumps({"ok": True, "notify_id": args.notify_id, "status": "sent"}, ensure_ascii=False))
            return 0
        mark_failure(args.notify_id, args.ack_error or "ack_failed", {})
        print(json.dumps({"ok": False, "notify_id": args.notify_id, "status": "failed"}, ensure_ascii=False))
        return 1

    content_override = None
    if args.text_file:
        content_override = Path(args.text_file).read_text(encoding="utf-8").strip()
    elif args.text:
        content_override = args.text.strip()

    kind = args.kind or ("raw" if content_override else None)
    if not kind:
        print(json.dumps({"error": "kind_or_text_required"}, ensure_ascii=False), file=sys.stderr)
        return 2

    event = _load(args.event_json)
    summary = _load(args.summary_json) or {}
    ctx = _load(args.ctx_json) or {}

    if kind == "raw":
        if not content_override:
            print(json.dumps({"error": "raw_needs_text"}, ensure_ascii=False), file=sys.stderr)
            return 2
        # use on_order path with override
        res = notify_safe(
            kind="on_order",
            event=event,
            summary={"mode": "on_order_live_gated", "n_proposed": 1, "n_to_write": 0, "skipped": [{"skip_reason": "within_min_step_20"}]},
            ctx=ctx,
            live=True,
            dry_run=args.dry_run,
            content_override=content_override,
            prepare_only=args.prepare_only,
        )
        print(json.dumps(redact_obj(res), ensure_ascii=False))
        return 0 if res.get("ok") or res.get("skipped") else 1

    if not args.force and not content_override:
        if not should_notify(kind=kind, live=True, summary=summary, dry_run=False):
            print(json.dumps({"ok": True, "skipped": True, "reason": "gated"}, ensure_ascii=False))
            return 0

    res = notify_safe(
        kind=kind,
        event=event,
        summary=summary,
        ctx=ctx,
        live=True,
        dry_run=args.dry_run,
        content_override=content_override,
        prepare_only=args.prepare_only,
    )
    # Fallback hint only when this item was not delivered over direct WS.
    if res.get("bundle") and not res.get("delivered"):
        b = res["bundle"]
        res["agent_deliver_hint"] = {
            "machine_id": b.get("machine_id"),
            "steps": [
                "CopyFromBox box_ps1 + box_target to remote_dir on machine_id",
                "Shell on machine: powershell -NoProfile -ExecutionPolicy Bypass -File <remote_ps1> <remote_target> <content_b64> <remote_out>",
                "Read remote_out (redacted); delete remote_dir files",
                f"python3 {ROOT}/bin/send_user_notify.py --ack --notify-id {res.get('notify_id')} --ok 1 --cleanup-staging",
            ],
            "box_run_dir": b.get("box_run_dir"),
        }
    print(json.dumps(redact_obj(res), ensure_ascii=False))
    return 0 if res.get("ok") or res.get("skipped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
