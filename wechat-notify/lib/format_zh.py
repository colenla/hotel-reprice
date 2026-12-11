"""Assemble short Chinese user-facing WeChat texts. No ids / PII / secrets."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

SH = timezone(timedelta(hours=8))

CHANNEL_ZH = {
    "ctrip": "携程",
    "meituan_hotel": "美团",
    "meituan": "美团",
    "tiktok": "抖音",
    "douyin": "抖音",
    "zhukeyun": "住客云",
    "ministore": "微店",
    "hostex_direct": "官方直连",
    "hostex": "官方直连",
    "direct": "官方直连",
}

KIND_ZH = {
    "new": "新单",
    "date_change": "改期",
    "cancelled": "取消",
    "status_change": "状态更新",
    "updated": "更新",
}


def _channel_zh(ch: str | None) -> str:
    if not ch:
        return "渠道"
    return CHANNEL_ZH.get(str(ch), str(ch))


def _kind_zh(kind: str | None) -> str:
    if not kind:
        return "进单"
    return KIND_ZH.get(str(kind), str(kind))


def _ymd(s: str | None) -> str | None:
    if not s:
        return None
    return str(s)[:10]


def _md_label(ymd: str | None) -> str:
    if not ymd:
        return ""
    try:
        d = date.fromisoformat(ymd[:10])
    except ValueError:
        return ymd
    return f"{d.month}/{d.day}"


def _relative_stay(check_in: str | None, check_out: str | None, *, now: datetime | None = None) -> str:
    now = now or datetime.now(SH)
    today = now.date()
    ci = date.fromisoformat(check_in[:10]) if check_in else None
    co = date.fromisoformat(check_out[:10]) if check_out else None
    parts = []
    if ci:
        if ci == today:
            parts.append("今晚入住")
        elif ci == today + timedelta(days=1):
            parts.append("明天入住")
        else:
            parts.append(f"{_md_label(ci.isoformat())}入住")
    if co:
        if co == today:
            parts.append("今晚离店")
        elif co == today + timedelta(days=1):
            parts.append("明天离店")
        else:
            parts.append(f"{_md_label(co.isoformat())}离店")
    return "、".join(parts) if parts else ""


def _prot_label(until: str | None, *, now: datetime | None = None) -> str | None:
    if not until:
        return None
    now = now or datetime.now(SH)
    try:
        dt = datetime.fromisoformat(until.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SH)
        dt = dt.astimezone(SH)
    except ValueError:
        return f"保护到 {until}"
    today = now.date()
    md = f"{dt.month}/{dt.day}"
    if dt.hour == 8 and dt.minute == 0:
        if dt.date() == today + timedelta(days=1):
            return "进单保护到明天早上 8 点"
        if dt.date() == today:
            return "进单保护到今天早上 8 点"
        return f"进单保护到 {md} 早上 8 点"
    return f"进单保护到 {md} {dt.hour}:{dt.minute:02d}"


def _fmt_yuan(val) -> str | None:
    """Format a yuan amount: 290.0 -> 290, keep 255.2."""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        s = str(val).strip()
        return s or None
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    s = f"{f:.2f}".rstrip("0").rstrip(".")
    return s


def _price_phrase(P_before: int | None, P_after: int | None, *, wrote: bool, held: bool) -> str:
    if wrote and P_before is not None and P_after is not None and P_before != P_after:
        return f"价格从 {P_before} 元改到 {P_after} 元"
    if held or (P_after is not None and (P_before is None or P_before == P_after)):
        p = P_after if P_after is not None else P_before
        if p is not None:
            return f"价格维持 {p} 元，没有改"
        return "价格维持现价，没有改"
    if P_after is not None:
        return f"目标价 {P_after} 元"
    return "未改价"


LOOSE_INVENTORY_PHRASES = ("余房不紧", "余房也还不紧", "不必机械加价")


def inventory_is_tight(ctx: dict[str, Any] | None) -> bool:
    """Leftover dropped or is now 0 — never describe the room as loose."""
    ctx = ctx or {}
    now = ctx.get("inventory_now")
    before = ctx.get("inventory_before")
    try:
        if now is not None and int(now) <= 0:
            return True
        if before is not None and now is not None and int(now) < int(before):
            return True
    except (TypeError, ValueError):
        return False
    return False


def _frac(n, cap) -> str | None:
    if n is None:
        return None
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    if cap is not None:
        try:
            return f"{n}/{int(cap)}"
        except (TypeError, ValueError):
            return str(n)
    return str(n)


def _inv_phrase(ctx: dict[str, Any]) -> str | None:
    before = ctx.get("inventory_before")
    now = ctx.get("inventory_now")
    cap = ctx.get("inventory_capacity")
    before_s = ctx.get("inventory_before_s")
    now_s = ctx.get("inventory_now_s")
    hotel = ctx.get("hotel_available_now")
    bits = []
    left = before_s or _frac(before, cap)
    right = now_s or _frac(now, cap)
    if left and right and left != right:
        bits.append(f"官方余房 {left} → {right}")
    elif right and left == right:
        bits.append(f"官方余房 {right}")
    elif right:
        bits.append(f"官方余房 {right}")
    elif left:
        bits.append(f"官方余房 {left}")
    if hotel is not None:
        bits.append(f"酒店当晚大约还剩 {int(hotel)} 间")
    return "\n".join(bits) if bits else None


def _readback_phrase(ctx: dict[str, Any], summary: dict[str, Any] | None = None) -> str | None:
    """三渠道官方读回：美团 / 携程(净价 if net) / 抖音。"""
    rb = (ctx or {}).get("channel_readback") or (ctx or {}).get("official_readback")
    channels = None
    if isinstance(rb, dict) and rb:
        channels = []
        for ch, val in rb.items():
            if ch.endswith("_note"):
                continue
            channels.append({
                "channel_type": ch,
                "readback": val,
                "note": rb.get(f"{ch}_note") or "",
            })
    if channels is None:
        checks = ((summary or {}).get("verify") or {}).get("checks") or []
        rows = []
        for chk in checks:
            if isinstance(chk, dict):
                rows.extend(chk.get("channels") or [])
        if not rows and isinstance((summary or {}).get("verify"), dict):
            rows = list(((summary or {}).get("verify") or {}).get("channels") or [])
        channels = [c for c in rows if isinstance(c, dict)]
    if not channels:
        return None
    order = ["meituan_hotel", "meituan", "ctrip", "tiktok", "douyin"]
    seen = set()
    parts = []
    def sort_key(c):
        ch = str(c.get("channel_type") or "")
        return order.index(ch) if ch in order else 99
    for c in sorted(channels, key=sort_key):
        ch = str(c.get("channel_type") or "")
        if ch in seen:
            continue
        seen.add(ch)
        zh = _channel_zh(ch)
        raw = c.get("readback")
        if raw is None:
            raw = c.get("observed_yuan_raw")
        if raw is None:
            continue
        note = str(c.get("note") or "")
        shown = _fmt_yuan(raw) or str(raw)
        if ch == "ctrip" and ("0.88" in note or "net" in note):
            parts.append(f"{zh}净价 {shown}")
        else:
            parts.append(f"{zh} {shown}")
    if not parts:
        return None
    return "读回：" + "、".join(parts)


def reason_contains_loose_inventory(text: str | None) -> bool:
    s = text or ""
    return any(p in s for p in LOOSE_INVENTORY_PHRASES)


def sanitize_reason_zh(text: str | None, ctx: dict[str, Any] | None = None) -> str | None:
    """Drop '余房不紧/不必机械加价' when leftover dropped or is 0."""
    if not text or not str(text).strip():
        return None
    s = str(text).strip().replace("\n", " ")
    if inventory_is_tight(ctx) and reason_contains_loose_inventory(s):
        return None
    if len(s) > 80:
        s = s[:79] + "…"
    return s


def _reason_zh(ctx: dict[str, Any], *, default: str | None = None) -> str | None:
    for k in ("reason_zh", "reason", "rationale_short"):
        v = ctx.get(k)
        if isinstance(v, str) and v.strip():
            s = sanitize_reason_zh(v, ctx)
            if s:
                return s
            # tight inventory stripped a loose-inventory reason; do not fall through to default
            return None
    if default and inventory_is_tight(ctx) and reason_contains_loose_inventory(default):
        return None
    return default


def format_on_order(
    event: dict[str, Any] | None,
    summary: dict[str, Any] | None,
    ctx: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> str:
    event = event or {}
    summary = summary or {}
    ctx = dict(ctx or {})
    now = now or datetime.now(SH)

    kind = event.get("kind") or summary.get("kind")
    rt = event.get("room_type") or ctx.get("room_type") or "该房型"
    ch = _channel_zh(event.get("channel_type") or ctx.get("channel_type"))
    stay = _relative_stay(event.get("check_in") or ctx.get("check_in"), event.get("check_out") or ctx.get("check_out"), now=now)

    n_to_write = int(summary.get("n_to_write") or 0)
    skipped = summary.get("skipped") or []
    write = summary.get("write") or {}
    n_ok = int(write.get("n_ok") or 0)
    wrote = bool(summary.get("posted")) and n_ok > 0 and n_to_write > 0
    held = (not wrote) and (
        n_to_write == 0
        or any(isinstance(s, dict) and "min_step" in str(s.get("skip_reason") or "") for s in skipped)
        or summary.get("action") == "cancel_does_not_auto_discount"
    )

    P_after = ctx.get("P_after")
    P_before = ctx.get("P_before")
    if P_after is None:
        for s in skipped:
            if isinstance(s, dict) and s.get("P_proposed") is not None:
                P_after = int(s["P_proposed"])
                if s.get("P_live") is not None:
                    P_before = int(s["P_live"])
                break
    if P_after is None and summary.get("to_write"):
        pass

    stay_line = stay.replace("、", "，") if stay else ""

    if kind == "cancelled" or summary.get("action") == "cancel_does_not_auto_discount":
        lines = [f"有一笔{_kind_zh(kind)}：{ch}{rt}"]
        if stay_line:
            lines.append(stay_line)
        lines.append("取消订单，不自动降价")
        inv = _inv_phrase(ctx)
        if inv:
            lines.extend(inv.splitlines())
        price = _price_phrase(P_before, P_after, wrote=False, held=True)
        if P_before is not None or P_after is not None:
            lines.append(price)
        reason = _reason_zh(ctx, default=None)
        if reason:
            lines.append(reason.rstrip("。"))
        return "\n".join(lines)

    head = f"刚进了一笔{ch}{rt}{_kind_zh(kind)}"

    inv = _inv_phrase(ctx)
    price = _price_phrase(P_before, P_after, wrote=wrote, held=held)
    loose_default = "今天不降价换量，余房也还不紧，不必机械加价"
    reason = _reason_zh(
        ctx,
        default=(loose_default if held and not wrote and not inventory_is_tight(ctx) else None),
    )
    readback = _readback_phrase(ctx, summary)

    prot = None
    for w in summary.get("protection_windows") or []:
        if isinstance(w, dict) and w.get("until"):
            prot = _prot_label(w.get("until"), now=now)
            break
    if not prot and ctx.get("protection_until"):
        prot = _prot_label(str(ctx["protection_until"]), now=now)

    lines = [head]
    if stay_line:
        lines.append(stay_line)
    if inv:
        lines.extend(inv.splitlines())
    lines.append(price)
    if reason:
        lines.append(reason.rstrip("。"))
    if readback:
        lines.append(readback)
    if prot:
        lines.append(prot)
    text = "\n".join(lines)
    # Safety: strip identifiers that must never appear
    for bad_key in ("change_id", "stay_key", "reservation_code", "listing_id", "event_id"):
        if bad_key in text:
            text = text.replace(str(event.get(bad_key) or ""), "")
            text = text.replace(str(summary.get(bad_key) or ""), "")
    return text


def format_morning(summary: dict[str, Any] | None, ctx: dict[str, Any] | None = None, *, now: datetime | None = None) -> str:
    summary = summary or {}
    ctx = ctx or {}
    now = now or datetime.now(SH)
    as_of = summary.get("as_of") or ctx.get("as_of") or now.date().isoformat()
    n_write = int(summary.get("n_to_write") or 0)
    n_prop = int(summary.get("n_proposed") or 0)
    write = summary.get("write") or {}
    n_ok = int(write.get("n_ok") or 0)
    wrote = bool(summary.get("posted")) and n_ok > 0 and n_write > 0

    # Summarize per-room holds/writes briefly
    results = summary.get("results") or []
    hold_n = 0
    write_rooms = []
    for r in results:
        if not isinstance(r, dict):
            continue
        if r.get("would_write") and wrote:
            rt = r.get("room_type")
            pb = r.get("P_current_strategy")
            pa = r.get("P_suggested")
            sd = r.get("stay_date")
            date_bit = f" {_md_label(sd)}" if sd else ""
            if rt and pa is not None:
                if pb is not None and int(pb) != int(pa):
                    write_rooms.append(f"{rt}{date_bit} {pb}→{pa}")
                else:
                    write_rooms.append(f"{rt}{date_bit} → {pa}")
        elif r.get("reason") in {"history_llm_recompute", "inventory_decreased_take_higher"} or (
            r.get("P_suggested") is not None and not r.get("would_write")
        ):
            hold_n += 1
        elif r.get("would_write") is False and r.get("P_suggested") is not None:
            hold_n += 1

    day = _md_label(as_of)
    if wrote:
        if write_rooms:
            shown = write_rooms[:16]
            detail = "\n".join(f"· {x}" for x in shown)
            if len(write_rooms) > 16:
                detail += f"\n· 等共 {len(write_rooms)} 个"
        else:
            detail = f"· {n_write} 个房型"
        extra = f"\n另有 {hold_n} 个维持" if hold_n else ""
        return f"早上 8 点历史重算（{day}）\n已写入：\n{detail}{extra}"
    # maintain-only morning
    skipped = summary.get("skipped") or []
    if n_prop or skipped or hold_n or n_write == 0:
        return f"早上 8 点历史重算（{day}）\n评估完成，价格维持、未改渠道价（拟写 {n_prop} / 实写 0）"
    return f"早上 8 点历史重算（{day}）\n无需要通知的价格变化"


def format_manual_review(summary: dict[str, Any] | None, ctx: dict[str, Any] | None = None) -> str:
    summary = summary or {}
    scope = summary.get("scope") or (ctx or {}).get("scope") or {}
    start = scope.get("start_date") or "?"
    end = scope.get("end_date") or start
    n_w = int(summary.get("n_written_cells") or 0)
    n_h = int(summary.get("n_hold_cells") or 0)
    n_e = int(summary.get("n_evaluated") or (n_w + n_h) or 0)
    if start == end:
        span = _md_label(start)
    else:
        span = f"{_md_label(start)}–{_md_label(end)}"
    if n_w > 0:
        return f"手工复核改价完成：{span} 共评估 {n_e} 格，写入 {n_w} 格，维持 {n_h} 格。"
    return f"手工复核改价完成：{span} 共评估 {n_e} 格，全部维持、未改渠道价。"


def assess_auto_text(
    text: str,
    ctx: dict[str, Any] | None = None,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return whether an auto draft must be suppressed and regenerated."""
    ctx = ctx or {}
    reasons = []
    if inventory_is_tight(ctx) and reason_contains_loose_inventory(text):
        reasons.append("loose_inventory_phrase_when_leftover_dropped_or_zero")
    pb, pa = ctx.get("P_before"), ctx.get("P_after")
    try:
        if pb is not None and pa is not None and int(pb) != int(pa):
            if "价格维持" in text or ("没有改" in text and f"{int(pb)} 元改到" not in text and f"{int(pb)}→" not in text):
                reasons.append("held_wording_but_price_changed")
    except (TypeError, ValueError):
        pass
    return {
        "suppress": bool(reasons),
        "reasons": reasons,
        "reason": ";".join(reasons) if reasons else None,
    }


def looks_like_forbidden_content(text: str) -> list[str]:
    """Heuristic checks for ids / secrets patterns in outgoing text."""
    problems = []
    if "change_id" in text or "stay_key" in text or "reservation_code" in text:
        problems.append("meta_key_literal")
    if "listing" in text.lower() and "id" in text.lower():
        problems.append("listing_id_hint")
    # long hex-like tokens
    import re
    if re.search(r"[0-9a-f]{20,}", text):
        problems.append("long_hex_token")
    return problems
