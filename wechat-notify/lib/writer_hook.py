"""Minimal hook for live writers — never affects exit codes / locks / ledgers."""
from __future__ import annotations

import re
from typing import Any

from .notify import notify_safe


_LEFTOVER_ARROW = re.compile(
    r"(?:leftover|avail)[^\d]{0,48}(\d+)\s*/\s*(\d+)\s*→\s*(\d+)\s*/\s*(\d+)",
    re.I,
)
_BARE_ARROW = re.compile(r"(\d+)\s*/\s*(\d+)\s*→\s*(\d+)\s*/\s*(\d+)")
_HOTEL_OCC = re.compile(r"hotel occ\s+(\d+)\s*/\s*(\d+)", re.I)


def _apply_leftover_match(ctx: dict[str, Any], m: re.Match) -> None:
    ctx["inventory_before"] = int(m.group(1))
    ctx["inventory_capacity"] = int(m.group(2))
    ctx["inventory_now"] = int(m.group(3))
    ctx["inventory_before_s"] = f"{int(m.group(1))}/{int(m.group(2))}"
    ctx["inventory_now_s"] = f"{int(m.group(3))}/{int(m.group(4))}"


def extract_on_order_ctx(
    event: dict[str, Any] | None,
    summary: dict[str, Any] | None,
    artifact: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Structured fields for WeChat: leftover, P before/after, official readback."""
    ctx: dict[str, Any] = {}
    event = event or {}
    summary = summary or {}
    rt = event.get("room_type")
    if artifact:
        cells = artifact.get("cells") or []
        for c in cells:
            if rt and c.get("room_type") != rt:
                continue
            if c.get("P_proposed") is not None:
                ctx["P_after"] = int(c["P_proposed"])
            if c.get("P_previous_target") is not None:
                ctx["P_before"] = int(c["P_previous_target"])
            elif c.get("P_live_observed") is not None and ctx.get("P_before") is None:
                ctx["P_before"] = int(c["P_live_observed"])
            for key in ("reason_zh", "rationale_zh"):
                if isinstance(c.get(key), str) and c.get(key).strip():
                    ctx["reason_zh"] = c[key].strip()
                    break
            for k in ("inventory_before", "inventory_now", "inventory_capacity"):
                if c.get(k) is not None:
                    ctx[k] = int(c[k])
            rat = " ".join(
                str(c.get(k) or "")
                for k in ("rationale_short", "rationale_long", "reason", "reason_zh")
            )
            m = _LEFTOVER_ARROW.search(rat) or (
                _BARE_ARROW.search(rat) if "→" in rat and "/" in rat else None
            )
            if m and "inventory_now" not in ctx:
                _apply_leftover_match(ctx, m)
            m2 = _HOTEL_OCC.search(rat)
            if m2:
                try:
                    ctx["hotel_available_now"] = int(m2.group(2)) - int(m2.group(1))
                except Exception:
                    pass
            break
    # fallback leftover from skipped / summary
    if ctx.get("inventory_now") is None:
        for s in summary.get("skipped") or []:
            if isinstance(s, dict) and s.get("inventory_now") is not None:
                ctx["inventory_now"] = int(s["inventory_now"])
                if s.get("inventory_before") is not None:
                    ctx["inventory_before"] = int(s["inventory_before"])
                break
    verify = summary.get("verify") or {}
    checks = verify.get("checks") or []
    channels = []
    for chk in checks:
        if isinstance(chk, dict):
            channels.extend(chk.get("channels") or [])
    if not channels:
        channels = list(verify.get("channels") or [])
    if channels:
        rb = {}
        for ch in channels:
            if not isinstance(ch, dict):
                continue
            typ = ch.get("channel_type")
            val = ch.get("readback")
            if val is None:
                val = ch.get("observed_yuan_raw")
            if typ and val is not None:
                rb[typ] = val
                if ch.get("note"):
                    rb[f"{typ}_note"] = ch.get("note")
        if rb:
            ctx["channel_readback"] = rb
    return ctx


def hook_on_order_live(
    *,
    event: dict[str, Any] | None,
    summary: dict[str, Any] | None,
    artifact: dict[str, Any] | None = None,
    live: bool = False,
    cached_receipt: bool = False,
) -> None:
    if not live or cached_receipt:
        return
    ctx = extract_on_order_ctx(event, summary, artifact)
    kind = "on_order"
    if (event or {}).get("kind") == "cancelled" or (summary or {}).get("action") == "cancel_does_not_auto_discount":
        kind = "on_order_cancel"
    notify_safe(kind=kind, event=event, summary=summary, ctx=ctx, live=True, cached_receipt=False)


def hook_morning_live(*, summary: dict[str, Any] | None, live: bool = False) -> None:
    if not live:
        return
    notify_safe(kind="morning", summary=summary, live=True)


def hook_manual_review_live(*, summary: dict[str, Any] | None, live: bool = False) -> None:
    if not live:
        return
    if (summary or {}).get("cached_receipt") or (summary or {}).get("dry_run"):
        return
    notify_safe(kind="manual_review", summary=summary, live=True)
