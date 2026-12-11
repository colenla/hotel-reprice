"""High-level notify_safe used by live writers. Never raises to caller."""
from __future__ import annotations

import json
import uuid
import os
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .format_zh import (
    assess_auto_text,
    format_manual_review,
    format_morning,
    format_on_order,
    looks_like_forbidden_content,
    sanitize_reason_zh,
)
from .outbox import enqueue, latest_failures, mark_failure, mark_sent
from .prepare_ps1 import prepare_send_bundle
from .secrets import assert_no_secret_leak, load_public_meta, redact_obj

SH = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parents[1]


def should_notify(
    *,
    kind: str,
    live: bool,
    summary: dict[str, Any] | None,
    silent_cron: bool = False,
    cached_receipt: bool = False,
    dry_run: bool = False,
) -> bool:
    """Gate: user-visible reprice/order outcomes only; never silent cron/reconcile."""
    if silent_cron or cached_receipt or dry_run or not live:
        return False
    summary = summary or {}
    if kind in {"on_order", "on_order_cancel"}:
        if summary.get("action") == "cancel_does_not_auto_discount" or summary.get("kind") == "cancelled":
            return True
        # completed live evaluation with write or maintain
        if summary.get("mode") == "on_order_live_gated":
            if summary.get("skipped") is True and summary.get("reason") == "no_valid_event_nights":
                return False
            # write or hold after propose
            if int(summary.get("n_proposed") or 0) > 0 or int(summary.get("n_to_write") or 0) > 0:
                return True
            if summary.get("skipped") and isinstance(summary.get("skipped"), list):
                return True
            write = summary.get("write") or {}
            if write.get("posted") is not None:
                return True
        return False
    if kind == "morning":
        if summary.get("mode") != "morning_live_gated":
            return False
        # notify write or maintain outcomes; skip empty protected-only with zero proposed
        n_prop = int(summary.get("n_proposed") or 0)
        n_write = int(summary.get("n_to_write") or 0)
        results = summary.get("results") or []
        if n_prop > 0 or n_write > 0:
            return True
        # maintain lines in results
        for r in results:
            if isinstance(r, dict) and r.get("P_suggested") is not None:
                return True
        return False
    if kind == "manual_review":
        return bool(summary) and not summary.get("dry_run") and not summary.get("cached_receipt")
    return False


def _build_content(kind: str, event, summary, ctx) -> str:
    if kind in {"on_order", "on_order_cancel"}:
        return format_on_order(event, summary, ctx)
    if kind == "morning":
        return format_morning(summary, ctx)
    if kind == "manual_review":
        return format_manual_review(summary, ctx)
    raise ValueError(f"unknown_kind:{kind}")


def _record_suppressed(original: str, corrected: str, reason: str, *, root: Path | None = None) -> None:
    """Write a local suppress receipt. Never sends. Skips when WECHAT_NOTIFY_DRY_RUN=1
    unless WECHAT_NOTIFY_SUPPRESS_DIR is set (tests / offline)."""
    dest_root = os.environ.get("WECHAT_NOTIFY_SUPPRESS_DIR")
    if dest_root:
        dest = Path(dest_root)
    elif root is not None:
        dest = Path(root)
    elif os.environ.get("WECHAT_NOTIFY_DRY_RUN") in {"1", "true", "True"}:
        return
    else:
        dest = ROOT / "suppressed"
    dest.mkdir(parents=True, exist_ok=True)
    nid = uuid.uuid4().hex
    rec = {
        "notify_id": nid,
        "at": datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        "status": "suppressed_wrong_text_auto_corrected",
        "reason": str(reason or "")[:500],
        "original_content": original,
        "corrected_content": corrected,
        "resend_path": "immediate_prepare_corrected",
    }
    path = dest / f"{nid}.json"
    path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def maybe_correct_on_order_text(
    content: str,
    *,
    event,
    summary,
    ctx,
) -> tuple[str, dict[str, Any]]:
    """If auto text is wrong, immediately rebuild the correct draft."""
    info: dict[str, Any] = {"suppressed": False, "corrected": False}
    verdict = assess_auto_text(content, ctx, summary)
    if not verdict.get("suppress"):
        return content, info
    ctx2 = dict(ctx or {})
    if "reason_zh" in ctx2:
        cleaned = sanitize_reason_zh(ctx2.get("reason_zh"), ctx2)
        if cleaned:
            ctx2["reason_zh"] = cleaned
        else:
            ctx2.pop("reason_zh", None)
    ctx2.pop("reason", None)
    ctx2.pop("rationale_short", None)
    corrected = format_on_order(event, summary, ctx2)
    info.update({
        "suppressed": True,
        "corrected": True,
        "suppressed_reason": verdict.get("reason"),
        "original_content": content,
        "corrected_content": corrected,
    })
    try:
        _record_suppressed(content, corrected, verdict.get("reason") or "")
    except Exception:
        info["suppress_record_error"] = True
    return corrected, info


def notify_safe(
    *,
    kind: str,
    event: dict[str, Any] | None = None,
    summary: dict[str, Any] | None = None,
    ctx: dict[str, Any] | None = None,
    live: bool = True,
    silent_cron: bool = False,
    cached_receipt: bool = False,
    dry_run: bool = False,
    prepare_only: bool | None = None,
    content_override: str | None = None,
) -> dict[str, Any]:
    """Best-effort WeChat notify. Never raises. Returns redacted status dict.

    prepare_only: if True, only enqueue+stage PS1 (set WECHAT_NOTIFY_PREPARE_ONLY=1
    to force this). Default is to attempt direct box WebSocket delivery to the
    configured gateway (ws://127.0.0.1:18080/ unless overridden).
    """
    out: dict[str, Any] = {"ok": False, "skipped": False}
    try:
        if prepare_only is None:
            prepare_only = os.environ.get("WECHAT_NOTIFY_PREPARE_ONLY", "0") in {"1", "true", "True"}
        # Force dry / offline
        if os.environ.get("WECHAT_NOTIFY_DRY_RUN") in {"1", "true", "True"}:
            dry_run = True
        if not should_notify(
            kind=kind,
            live=live,
            summary=summary,
            silent_cron=silent_cron,
            cached_receipt=cached_receipt,
            dry_run=False if content_override else dry_run,
        ) and not content_override:
            # content_override used by CLI for explicit sends; still respect dry_run flag below
            if not content_override:
                out.update({"skipped": True, "reason": "gated_silent_or_not_user_facing"})
                return out

        content = content_override or _build_content(kind, event, summary, ctx)
        if kind in {"on_order", "on_order_cancel"} and not content_override:
            content, corr = maybe_correct_on_order_text(
                content, event=event, summary=summary, ctx=ctx,
            )
            if corr.get("suppressed"):
                out["suppressed_wrong_text"] = True
                out["corrected"] = bool(corr.get("corrected"))
                out["resend_prepared"] = bool(corr.get("corrected"))
                out["suppressed_reason"] = corr.get("suppressed_reason")
                orig = corr.get("original_content") or ""
                out["original_content_preview"] = orig[:80] + ("…" if len(orig) > 80 else "")
        problems = looks_like_forbidden_content(content)
        if problems:
            mark_failure(None, "forbidden_content:" + ",".join(problems), {"kind": kind, "content": content[:200]})
            out.update({"reason": "forbidden_content", "problems": problems})
            return out
        try:
            assert_no_secret_leak(content)
        except Exception as e:
            mark_failure(None, str(e), {"kind": kind})
            out.update({"reason": "secret_leak_blocked"})
            return out

        out["content_preview"] = content[:80] + ("…" if len(content) > 80 else "")

        if dry_run or os.environ.get("WECHAT_NOTIFY_DRY_RUN") in {"1", "true", "True"}:
            out.update({"ok": True, "dry_run": True, "prepared": False, "skipped_send": True})
            return out

        meta = {
            "kind": kind,
            "summary_mode": (summary or {}).get("mode"),
            "event_kind": (event or {}).get("kind"),
            "room_type": (event or {}).get("room_type"),
            "at": datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
        }
        pub = load_public_meta()
        rec = enqueue({
            "kind": kind,
            "content": content,
            "meta": meta,
            "machine": pub.get("machine"),
        })
        nid = rec["notify_id"]
        out["notify_id"] = nid

        bundle = prepare_send_bundle(content, notify_id=nid)
        out["bundle"] = {
            "notify_id": bundle["notify_id"],
            "machine_id": bundle["machine_id"],
            "box_run_dir": bundle["box_run_dir"],
            "remote_dir": bundle["remote_dir"],
            "content_preview": bundle["content_preview"],
            "powershell_args_len": len(bundle["powershell_args"]),
        }
        # prepare_only: stage only; do not auto-flush other outbox items.
        if prepare_only:
            out.update({
                "ok": True,
                "prepared": True,
                "deliver": "pending_agent_machine_shell",
                "note": "staged PS1+target; routine/parent must CopyFromBox+PowerShell on user PC then ack",
            })
            return out

        # Default: send this new item from the box over direct WS. On failure
        # leave it in outbox, log a sanitized failure, and do not raise.
        skip_direct = os.environ.get("WECHAT_NOTIFY_DIRECT_WS", "1") in {"0", "false", "False"}
        if not skip_direct:
            try:
                from .gateway import gateway_public
                from .prepare_ps1 import cleanup_bundle
                from .ws_send import send_text

                pub_gw = gateway_public()
                out["gateway"] = pub_gw
                ws_res = send_text(content)
                out["ws"] = {k: ws_res.get(k) for k in (
                    "ok", "via", "host", "port", "path", "tls", "url",
                    "handshake", "init", "init_ok", "send", "error", "content_len",
                ) if k in ws_res}
                if ws_res.get("ok"):
                    mark_sent(nid, {"via": "direct_ws", "gateway": pub_gw, "ws": out["ws"]})
                    try:
                        cleanup_bundle(nid)
                    except Exception:
                        pass
                    out.update({
                        "ok": True,
                        "prepared": True,
                        "delivered": True,
                        "deliver": "direct_ws",
                    })
                    return out
                err = str(ws_res.get("error") or "direct_ws_failed")[:300]
                mark_failure(nid, f"direct_ws_failed:{err}", {"kind": kind, "gateway": pub_gw, "ws": out["ws"]})
                out.update({
                    "ok": False,
                    "prepared": True,
                    "delivered": False,
                    "reason": "direct_ws_failed",
                    "deliver": "pending_agent_machine_shell",
                    "note": "direct WS failed; item left in outbox for optional CopyFromBox fallback",
                })
                # Fall through to optional deliver_cmd; if none, return this status.
            except Exception as e:
                try:
                    from .gateway import gateway_public as _gp
                    pub_gw = _gp()
                except Exception:
                    pub_gw = {}
                mark_failure(
                    nid,
                    f"direct_ws_exception:{type(e).__name__}:{e}"[:400],
                    {"kind": kind, "gateway": pub_gw},
                )
                out.update({
                    "ok": False,
                    "prepared": True,
                    "delivered": False,
                    "reason": f"direct_ws_exception:{type(e).__name__}",
                    "deliver": "pending_agent_machine_shell",
                    "note": "direct WS failed; item left in outbox for optional CopyFromBox fallback",
                })

        # Optional hook: external deliver command receives notify_id
        deliver_cmd = os.environ.get("WECHAT_NOTIFY_DELIVER_CMD")
        if deliver_cmd:
            import subprocess
            r = subprocess.run(
                deliver_cmd.format(notify_id=nid, run_dir=bundle["box_run_dir"]),
                shell=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if r.returncode == 0:
                mark_sent(nid, {"via": "WECHAT_NOTIFY_DELIVER_CMD", "stdout": (r.stdout or "")[:300]})
                try:
                    from .prepare_ps1 import cleanup_bundle
                    cleanup_bundle(nid)
                except Exception:
                    pass
                out.update({"ok": True, "prepared": True, "delivered": True, "deliver": "deliver_cmd"})
                return out
            mark_failure(nid, f"deliver_cmd_exit_{r.returncode}:{(r.stderr or r.stdout or '')[:300]}", {"kind": kind})
            out.update({"ok": False, "prepared": True, "delivered": False, "reason": "deliver_cmd_failed", "deliver": "pending_agent_machine_shell"})
            return out

        if out.get("deliver") == "pending_agent_machine_shell":
            return out
        out.update({"ok": False, "prepared": True, "delivered": False, "reason": "needs_transport", "deliver": "pending_agent_machine_shell"})
        return out
    except Exception as e:
        try:
            mark_failure(out.get("notify_id"), f"{type(e).__name__}:{e}", {"kind": kind, "trace": traceback.format_exc()[-500:]})
        except Exception:
            pass
        out.update({"ok": False, "reason": f"notify_exception:{type(e).__name__}"})
        return out


def failures_for_parent(limit: int = 10) -> list[dict[str, Any]]:
    return latest_failures(limit=limit)
