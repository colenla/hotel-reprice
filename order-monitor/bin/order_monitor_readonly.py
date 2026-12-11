#!/usr/bin/env python3
"""Read-only Hostex order monitor — no price/inventory writes.

Exit codes (for platform routines):
  0  success; no actionable change (silent for routines)
  1  success WITH new/changed/cancelled suggestions (notify user)
  2  auth
  3  network/API
  5  bad state / unexpected

Default: GET only. HTTP POST of any path is hard-blocked.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import json
import os
import ssl
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
LOGS = ROOT / "logs"
DELIVER = Path("/workspace/deliverables/keyi-order-monitor-readonly-20261119")
BASE_DIRECT = "https://api.myhostex.com/v3"
# Optional domestic VPS readonly proxy — OFF by default. Enable only when proxy is deployed
# and KEYI_HOSTEX_READONLY_PROXY_BASE + KEYI_HOSTEX_READONLY_PROXY_TOKEN are set.
# Never put Hostex token in proxy client headers when using proxy (proxy holds Hostex token).
BASE = os.environ.get("KEYI_HOSTEX_READONLY_PROXY_BASE", "").strip() or BASE_DIRECT
USE_PROXY = bool(os.environ.get("KEYI_HOSTEX_READONLY_PROXY_BASE", "").strip())
PROXY_CALLER_TOKEN_ENV = "KEYI_HOSTEX_READONLY_PROXY_TOKEN"
TOKEN_PATH = Path(os.environ.get("HOSTEX_ACCESS_TOKEN_FILE", str(Path(__file__).resolve().parents[2] / "config" / "secrets" / "hostex-access-token")))
TOKEN_FALLBACK = Path(os.environ.get("HOSTEX_ACCESS_TOKEN_FALLBACK", str(TOKEN_PATH)))
ANCHOR_CSV = Path(os.environ.get("HOSTEX_ANCHOR_CSV", str(Path(__file__).resolve().parents[2] / "config" / "history" / "anchor_ledger.example.csv")))
ALLOWED_GET = {("/reservations",), ("/room_types",), ("/availabilities",)}
# normalize as path only
ALLOWED_PATHS = {"/reservations", "/room_types", "/availabilities", "/properties"}
SHANGHAI = timezone(timedelta(hours=8))
FINGERPRINT_STATE = STATE / "stay_fingerprints.json"
PENDING_CHANGES = STATE / "pending_on_order_changes.json"
LAST_SUMMARY = LOGS / "last_run_summary.json"
# ephemeral HMAC key material derived per process from box machine-id + fixed label; not a secret store
# stay keys are non-reversible for deliverables
# Transient network retries (SSL EOF / reset / timeout) — not for auth failures
NETWORK_RETRY_ATTEMPTS = 3  # total tries
NETWORK_RETRY_BACKOFF_S = (0.8, 1.6, 3.2)

_TOKEN = None
_PROXY_CALLER_TOKEN = None
_CALLS: list[dict] = []


class AuthError(Exception):
    pass


class ApiError(Exception):
    pass


def now_sh() -> str:
    return datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def load_token() -> None:
    global _TOKEN, _PROXY_CALLER_TOKEN
    if USE_PROXY:
        # Caller authenticates to VPS proxy with a separate readonly proxy token.
        # Hostex token stays on VPS only.
        pt = (os.environ.get(PROXY_CALLER_TOKEN_ENV) or "").strip()
        if not pt:
            raise AuthError("proxy caller token missing (KEYI_HOSTEX_READONLY_PROXY_TOKEN)")
        _PROXY_CALLER_TOKEN = pt
        _TOKEN = None
        return
    path = TOKEN_PATH if TOKEN_PATH.is_file() else TOKEN_FALLBACK
    if not path.is_file():
        raise AuthError("token missing")
    raw = path.read_bytes().decode("utf-8").strip()
    if not raw:
        raise AuthError("token empty")
    _TOKEN = raw


def wipe() -> None:
    global _TOKEN, _PROXY_CALLER_TOKEN
    _TOKEN = None
    _PROXY_CALLER_TOKEN = None


def is_transient_network_error(exc: BaseException) -> bool:
    """SSL EOF / connection reset / timeout — retryable. Auth is never retryable here."""
    if isinstance(exc, AuthError):
        return False
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, ssl.SSLError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return True
        msg = str(reason).lower() if reason is not None else str(exc).lower()
        needles = (
            "unexpected_eof", "eof occurred", "connection reset", "connection aborted",
            "broken pipe", "timed out", "temporary failure", "network is unreachable",
            "name or service not known",  # brief DNS blip — still retry once-ish
            "ssl", "econnreset", "econnaborted",
        )
        return any(n in msg for n in needles)
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ConnectionError)):
        return True
    msg = str(exc).lower()
    return any(n in msg for n in ("unexpected_eof", "eof occurred", "connection reset", "timed out", "ssl"))


def stay_hmac_key() -> bytes:
    # process-local: machine-id if present else random-ish from inode of state dir
    mid = Path("/etc/machine-id")
    raw = mid.read_bytes() if mid.is_file() else str(STATE).encode()
    return hashlib.sha256(b"keyi-order-monitor|" + raw).digest()


def anon_stay_key(stay_code: str | None, reservation_code: str | None) -> str:
    material = f"{stay_code or ''}|{reservation_code or ''}".encode()
    return hmac.new(stay_hmac_key(), material, hashlib.sha256).hexdigest()[:24]


def expand_nights(cin: str, cout: str) -> list[str]:
    a = date.fromisoformat(cin)
    b = date.fromisoformat(cout)
    out = []
    d = a
    while d < b:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def api_get(path: str, query: dict | None = None, timeout: int = 90) -> dict:
    if path not in ALLOWED_PATHS:
        raise ApiError(f"path not allowed: {path}")
    # hard ban any accidental POST usage in this process
    url = BASE.rstrip("/") + path
    if query:
        url += "?" + urlencode(query, doseq=True)
    if USE_PROXY:
        headers = {
            "Authorization": f"Bearer {_PROXY_CALLER_TOKEN}",
            "X-Keyi-Proxy-Scope": "hostex-readonly-get",
            "Accept": "application/json",
            "User-Agent": "keyi-order-monitor-readonly/20261119",
        }
    else:
        headers = {
            "Hostex-Access-Token": _TOKEN,
            "Accept": "application/json",
            "User-Agent": "keyi-order-monitor-readonly/20261119",
        }
    last_err: BaseException | None = None
    for attempt in range(1, NETWORK_RETRY_ATTEMPTS + 1):
        req = Request(url, method="GET", headers=headers)
        t0 = time.time()
        try:
            with urlopen(req, context=ssl.create_default_context(), timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                http_status = resp.status
        except HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            http_status = e.code
        except (URLError, ssl.SSLError, TimeoutError, ConnectionError) as e:
            elapsed = round(time.time() - t0, 3)
            transient = is_transient_network_error(e)
            _CALLS.append({
                "ts": now_sh(), "method": "GET", "path": path,
                "http_status": None, "error_code": None, "ok": False,
                "elapsed_s": elapsed, "attempt": attempt,
                "transient": transient, "error": type(e).__name__,
                "via_proxy": USE_PROXY,
            })
            if transient and attempt < NETWORK_RETRY_ATTEMPTS:
                time.sleep(NETWORK_RETRY_BACKOFF_S[min(attempt - 1, len(NETWORK_RETRY_BACKOFF_S) - 1)])
                last_err = e
                continue
            raise ApiError(f"network: {e}") from e
        elapsed = round(time.time() - t0, 3)
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"error_code": -1, "error_msg": "bad json"}
        # never leak tokens into logs/parsed echoes
        for secret in filter(None, [_TOKEN, _PROXY_CALLER_TOKEN]):
            if isinstance(parsed.get("error_msg"), str) and secret in parsed["error_msg"]:
                parsed["error_msg"] = "***"
        ec = parsed.get("error_code")
        em = parsed.get("error_msg")
        ok = http_status == 200 and ec == 200
        _CALLS.append({
            "ts": now_sh(), "method": "GET", "path": path,
            "http_status": http_status, "error_code": ec, "ok": ok, "elapsed_s": elapsed,
            "attempt": attempt, "via_proxy": USE_PROXY,
        })
        if http_status == 401 or ec == 401 or (isinstance(em, str) and "Invalid access token" in em):
            raise AuthError(f"auth {path}")
        if not ok:
            # 5xx may be transient at edge; retry once-ish
            if http_status and http_status >= 500 and attempt < NETWORK_RETRY_ATTEMPTS:
                time.sleep(NETWORK_RETRY_BACKOFF_S[min(attempt - 1, len(NETWORK_RETRY_BACKOFF_S) - 1)])
                last_err = ApiError(f"API {path} http={http_status} ec={ec} em={em}")
                continue
            raise ApiError(f"API {path} http={http_status} ec={ec} em={em}")
        return parsed
    raise ApiError(f"network after retries: {last_err}")


def load_room_type_map() -> dict[int, str]:
    prop_to_rt: dict[int, str] = {}
    offset = 0
    while offset <= 5000:
        raw = api_get("/room_types", {"offset": offset, "limit": 100})
        data = raw.get("data") or {}
        rts = data.get("room_types") or []
        for rt in rts:
            title = rt.get("title") or rt.get("name") or ""
            rooms = rt.get("rooms") or rt.get("properties") or rt.get("property_ids") or []
            if isinstance(rooms, list):
                for item in rooms:
                    if isinstance(item, dict):
                        pid = item.get("id") or item.get("property_id")
                        if pid is not None:
                            prop_to_rt[int(pid)] = title
                    elif isinstance(item, (int, str)) and str(item).isdigit():
                        prop_to_rt[int(item)] = title
        if len(rts) < 100:
            break
        offset += 100
        time.sleep(0.15)
    return prop_to_rt


def load_all_property_ids() -> list[int]:
    out = []
    offset = 0
    while offset <= 5000:
        raw = api_get("/properties", {"offset": offset, "limit": 100})
        data = raw.get("data") or {}
        chunk = data.get("properties") or []
        for pr in chunk:
            if isinstance(pr, dict) and pr.get("id") is not None:
                out.append(int(pr["id"]))
        if len(chunk) < 100:
            break
        offset += 100
        time.sleep(0.15)
    return out


def fetch_reservations_window(start_co: str, end_co: str) -> list[dict]:
    """Operational fields only — strip guest PII immediately."""
    out = []
    offset = 0
    while offset <= 5000:
        raw = api_get("/reservations", {
            "offset": offset,
            "limit": 100,
            "start_check_out_date": start_co,
            "end_check_out_date": end_co,
            "order_by": "check_in_date",
        })
        data = raw.get("data") or {}
        chunk = data.get("reservations") or []
        if not chunk:
            break
        for rv in chunk:
            if not isinstance(rv, dict):
                continue
            # copy only safe fields
            out.append({
                "stay_code": rv.get("stay_code") or rv.get("code"),
                "reservation_code": rv.get("reservation_code"),
                "status": rv.get("status"),
                "channel_type": rv.get("channel_type"),
                "property_id": rv.get("property_id"),
                "check_in_date": rv.get("check_in_date"),
                "check_out_date": rv.get("check_out_date"),
                "booked_at": rv.get("booked_at"),
                "cancelled_at": rv.get("cancelled_at"),
                "created_at": rv.get("created_at"),
                "updated_at": rv.get("updated_at"),
            })
        if len(chunk) < 100:
            break
        offset += 100
        time.sleep(0.2)
    return out


def fetch_avail(prop_ids: list[int], start: str, end: str) -> dict[tuple[str, int], bool]:
    """Return (date, property_id) -> available bool when parseable."""
    if not prop_ids:
        return {}
    raw = api_get("/availabilities", {
        "property_ids": ",".join(str(i) for i in prop_ids),
        "start_date": start,
        "end_date": end,
    })
    data = raw.get("data") or {}
    result: dict[tuple[str, int], bool] = {}

    def coerce(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v) if v in (0, 1) else v > 0
        if isinstance(v, str):
            return v.lower() in ("available", "open", "true", "yes", "1")
        return None

    seq = data.get("availabilities") or data.get("properties") or data.get("days") or []
    if isinstance(seq, list):
        for item in seq:
            if not isinstance(item, dict):
                continue
            if "date" in item and ("property_id" in item or "id" in item):
                pid = int(item.get("property_id") or item.get("id"))
                av = coerce(item.get("available") if "available" in item else item.get("availability"))
                if av is not None:
                    result[(item["date"], pid)] = bool(av)
            elif "date" in item and isinstance(item.get("properties"), list):
                for pr in item["properties"]:
                    if isinstance(pr, dict) and pr.get("id") is not None:
                        av = coerce(pr.get("available") if "available" in pr else pr.get("availability"))
                        if av is not None:
                            result[(item["date"], int(pr["id"]))] = bool(av)
            elif ("property_id" in item or "id" in item) and isinstance(
                item.get("days") or item.get("dates") or item.get("availabilities"), list
            ):
                pid = int(item.get("property_id") or item.get("id"))
                for day in (item.get("days") or item.get("dates") or item.get("availabilities")):
                    if isinstance(day, dict) and day.get("date"):
                        av = coerce(day.get("available") if "available" in day else day.get("availability"))
                        if av is not None:
                            result[(day["date"], pid)] = bool(av)
    return result


def fingerprint(rec: dict, room_type: str) -> str:
    # Material stay identity only. updated_at / irrelevant timestamps must not
    # create a new change, reprice, or notification.
    payload = "|".join([
        str(rec.get("status") or ""),
        str(rec.get("check_in_date") or rec.get("check_in") or ""),
        str(rec.get("check_out_date") or rec.get("check_out") or ""),
        room_type,
        str(rec.get("cancelled_at") or ""),
    ])
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def material_stay_fields(stay: dict) -> tuple[str, str, str, str]:
    return (
        str(stay.get("status_bucket") or ""),
        str(stay.get("check_in") or stay.get("check_in_date") or ""),
        str(stay.get("check_out") or stay.get("check_out_date") or ""),
        str(stay.get("room_type") or ""),
    )


def classify_stay_change(old: dict | None, cur: dict) -> str | None:
    """Return a pending kind, or None for same-order timestamp/status noise.

    First-seen stays are new (or cancelled). Date changes and cancellations are
    new evidence. A later updated_at or non-cancel status bucket change on an
    already-seen stay is not enqueued, not priced, and not notified; the
    fingerprint baseline still advances.
    """
    if old is None:
        return "cancelled" if cur.get("status_bucket") == "cancelled" else "new"
    if material_stay_fields(old) == material_stay_fields(cur):
        return None
    if cur.get("status_bucket") == "cancelled":
        return "cancelled"
    if (old.get("check_in"), old.get("check_out")) != (cur.get("check_in"), cur.get("check_out")):
        return "date_change"
    return None


def load_prev() -> dict:
    if FINGERPRINT_STATE.is_file():
        try:
            data = json.loads(FINGERPRINT_STATE.read_text())
            if not isinstance(data, dict) or not isinstance(data.get("stays"), dict):
                raise RuntimeError("invalid fingerprint baseline schema")
            return data
        except Exception as e:
            raise RuntimeError("corrupt fingerprint baseline; refusing reset") from e
    return {"stays": {}, "version": 1}


def save_prev(state: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    import pipeline_sync as sync
    sync.atomic_write_json(FINGERPRINT_STATE, state)

def change_id_for(stay_key: str, fingerprint_hex: str, kind: str) -> str:
    return f"{stay_key}:{fingerprint_hex}:{kind}"


def load_pending_changes(path: Path | None = None) -> list:
    path = path or PENDING_CHANGES
    if not path.is_file():
        return []
    import pipeline_sync as sync
    with sync.pipeline_lock():
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise RuntimeError("invalid pending schema")
        return items


def save_pending_changes(items: list, path: Path | None = None) -> None:
    """Compatibility appender, never a stale whole-file replacement."""
    import pipeline_sync as sync
    path = path or PENDING_CHANGES
    with sync.pipeline_lock():
        existing = load_pending_changes(path)
        sync.atomic_write_json(path, {"version": 1, "updated_at": now_sh(),
                                    "items": sync.merge_pending_items(existing, items)})


def merge_pending_items(existing: list, new_items: list) -> list:
    by_id = {}
    for it in existing:
        cid = it.get("change_id")
        if cid:
            by_id[cid] = it
    for it in new_items:
        cid = it.get("change_id")
        if cid:
            by_id[cid] = it
    return list(by_id.values())


def _pending_count_safe() -> int:
    import pipeline_sync as sync
    with sync.pipeline_lock():
        return len(sync.load_pending_unlocked())


def load_temp_targets() -> dict[tuple[str, str], int]:
    """Temporary 22-30 freeze table used as execution reference when no dynamic targets."""
    out = {}
    if not ANCHOR_CSV.is_file():
        return out
    for r in csv.DictReader(open(ANCHOR_CSV, encoding="utf-8")):
        out[(r["stay_date"], r["room_type"])] = int(r["P_anchor"])
    return out


def classify_status(st: str | None, cancelled_at) -> str:
    s = (st or "").lower()
    if cancelled_at or s in ("cancelled", "canceled", "denied", "timeout"):
        return "cancelled"
    if s in ("accepted", "wait_pay", "wait_accept"):
        return "active"
    return s or "unknown"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--deliver", action="store_true")
    ap.add_argument("--days-back", type=int, default=7, help="checkout window start = today-days_back")
    ap.add_argument("--quiet-if-unchanged", action="store_true", default=True)
    args = ap.parse_args()
    LOGS.mkdir(parents=True, exist_ok=True)
    started = now_sh()
    today = datetime.now(SHANGHAI).date()

    try:
        load_token()
        prop_to_rt = load_room_type_map()
        # checkout window: today-days_back .. today+60 (capped by 180 rule externally)
        start_co = (today - timedelta(days=args.days_back)).isoformat()
        end_co = (today + timedelta(days=60)).isoformat()
        stays_raw = fetch_reservations_window(start_co, end_co)

        # normalize
        current = {}
        prop_ids = set()
        night_min = night_max = None
        for rv in stays_raw:
            cin, cout = rv.get("check_in_date"), rv.get("check_out_date")
            if not cin or not cout:
                continue
            pid = rv.get("property_id")
            rt = prop_to_rt.get(int(pid), "unmapped") if pid is not None else "unmapped"
            if pid is not None:
                prop_ids.add(int(pid))
            sk = anon_stay_key(str(rv.get("stay_code") or ""), str(rv.get("reservation_code") or ""))
            nights = expand_nights(cin, cout)
            if nights:
                night_min = min(nights) if night_min is None else min(night_min, min(nights))
                night_max = max(nights) if night_max is None else max(night_max, max(nights))
            st = classify_status(rv.get("status"), rv.get("cancelled_at"))
            fp = fingerprint(rv, rt)
            current[sk] = {
                "stay_key": sk,
                "room_type": rt,
                "property_id_present": pid is not None,
                "check_in": cin,
                "check_out": cout,
                "nights": nights,
                "status_bucket": st,
                "channel_type": rv.get("channel_type") or "",
                "fingerprint": fp,
                "updated_at": rv.get("updated_at") or "",
                "order_created_at": rv.get("created_at") or "",
                "order_booked_at": rv.get("booked_at") or "",
            }

        # availabilities for night span (physical) — prefer full property set
        all_pids = load_all_property_ids() or sorted(prop_ids)
        avail_map = {}
        if all_pids and night_min and night_max:
            avail_map = fetch_avail(all_pids, night_min, night_max)

        # rollup avail by room_type × date
        caps = defaultdict(int)
        for pid, rt in prop_to_rt.items():
            caps[rt] += 1
        avail_by_rt_date = defaultdict(lambda: {"available": 0, "capacity": 0})
        # capacity fixed per rt; available = count available props that night
        dates = set()
        if night_min and night_max:
            d0 = date.fromisoformat(night_min)
            d1 = date.fromisoformat(night_max)
            while d0 <= d1:
                dates.add(d0.isoformat())
                d0 += timedelta(days=1)
        for rt, cap in caps.items():
            pids = [pid for pid, rtx in prop_to_rt.items() if rtx == rt]
            for ds in dates:
                avail_c = 0
                known = 0
                for pid in pids:
                    if (ds, pid) in avail_map:
                        known += 1
                        if avail_map[(ds, pid)]:
                            avail_c += 1
                avail_by_rt_date[(rt, ds)] = {
                    "available": avail_c if known else "",
                    "capacity": cap,
                    "known_props": known,
                }

        targets = load_temp_targets()
        prev = load_prev()
        prev_stays = prev.get("stays") or {}

        changes = []
        # new / date_change / cancelled only; same-order time/status noise is silent
        for sk, cur in current.items():
            old = prev_stays.get(sk)
            kind = classify_stay_change(old, cur)
            if not kind:
                continue

            nights_eval = list(cur["nights"])
            if kind == "date_change" and old:
                # union
                nights_eval = sorted(set(old.get("nights") or []) | set(cur["nights"]))
            if kind == "cancelled" and old:
                nights_eval = list(old.get("nights") or cur["nights"])

            suggestions = []
            for ds in nights_eval:
                key = (ds, cur["room_type"])
                P = targets.get(key)
                inv = avail_by_rt_date.get((cur["room_type"], ds), {})
                suggestions.append({
                    "stay_date": ds,
                    "room_type": cur["room_type"],
                    "exec_price_ref": P if P is not None else None,
                    "exec_price_ref_source": (
                        "temp_freeze_ledger_22_30" if P is not None else "missing_no_dynamic_target"
                    ),
                    "available": inv.get("available", ""),
                    "capacity": inv.get("capacity", ""),
                    "pending": [
                        "on_order_protection_duration_undefined",
                        "morning_restore_vs_on_order_conflict_unresolved",
                    ],
                    "action": "suggest_only_no_write",
                    "note": "cancel_does_not_auto_discount" if kind == "cancelled" else "llm_decision_required_before_any_write",
                })

            cid = change_id_for(sk, cur["fingerprint"], kind)
            changes.append({
                "change_kind": kind,
                "change_id": cid,
                "stay_key": sk,
                "fingerprint": cur["fingerprint"],
                "room_type": cur["room_type"],
                "channel_type": cur["channel_type"],
                "check_in": cur["check_in"],
                "check_out": cur["check_out"],
                "check_in_before": (old or {}).get("check_in"),
                "check_out_before": (old or {}).get("check_out"),
                "order_created_at": cur.get("order_created_at") or "",
                "order_booked_at": cur.get("order_booked_at") or "",
                "nights_eval": nights_eval,
                "status_bucket": cur["status_bucket"],
                "suggestions": suggestions,
            })

        # disappeared active stays → possible cancel not in window; skip aggressive guessing

        # Durable pending BEFORE fingerprint baseline (crash recovery for on-order).
        # Webhook/cron both consume the same pending file; do not price from webhook payload.
        # All pending mutations use the same cross-process lock as pending_on_order.py.
        if changes:
            pending_items = []
            for c in changes:
                pending_items.append({
                    "change_id": c["change_id"],
                    "change_kind": c["change_kind"],
                    "stay_key": c["stay_key"],
                    "fingerprint": c["fingerprint"],
                    "room_type": c["room_type"],
                    "channel_type": c["channel_type"],
                    "check_in": c["check_in"],
                    "check_out": c["check_out"],
                    "check_in_before": c.get("check_in_before"),
                    "check_out_before": c.get("check_out_before"),
                    "nights_eval": c["nights_eval"],
                    "status_bucket": c["status_bucket"],
                    "detected_at": now_sh(),
                    "order_created_at": c.get("order_created_at") or "",
                    "order_booked_at": c.get("order_booked_at") or "",
                })
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                import pipeline_sync as _psync  # noqa: WPS433
                _psync.append_pending_items(pending_items)
            except Exception as e:
                # Fail closed: do not advance fingerprints if pending cannot be durably merged.
                print(json.dumps({"error": "pending_append_failed", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
                return 5

        # update fingerprint baseline AFTER pending is durable
        new_state = {"version": 1, "updated_at": now_sh(), "stays": {}}
        for sk, cur in current.items():
            new_state["stays"][sk] = {
                "fingerprint": cur["fingerprint"],
                "check_in": cur["check_in"],
                "check_out": cur["check_out"],
                "nights": cur["nights"],
                "status_bucket": cur["status_bucket"],
                "room_type": cur["room_type"],
            }
        save_prev(new_state)

        summary = {
            "pulled_at": started,
            "finished_at": now_sh(),
            "mode": "readonly_order_monitor",
            "base_mode": ("proxy" if USE_PROXY else "direct"),
            "network_retry_attempts": NETWORK_RETRY_ATTEMPTS,
            "base": BASE,
            "checkout_window": [start_co, end_co],
            "n_stays_scanned": len(current),
            "n_changes": len(changes),
            "change_kinds": {k: sum(1 for c in changes if c["change_kind"] == k) for k in
                             ("new", "date_change", "cancelled", "status_change", "updated")},
            "exec_price_ref": "temp_freeze_ledger_22_30 when present; else missing",
            "writes": False,
            "post_blocked": True,
            "pending_on_order_path": str(PENDING_CHANGES),
            "pending_on_order_count": _pending_count_safe(),
            "pending_user_params": [
                "on_order_protection_duration",
                "morning_restore_clock",
                "morning_restore_vs_on_order_conflict_rule",
            ],
            "master_policy": "2026-11-19-t30-user",
            "scheduler": "NOT_CREATED — parent may attach platform routine to this script",
        }
        # anonymized change digest for logs
        digest = []
        for c in changes:
            digest.append({
                "change_kind": c["change_kind"],
                "change_id": c.get("change_id"),
                "stay_key": c["stay_key"],
                "room_type": c["room_type"],
                "channel_type": c["channel_type"],
                "nights_eval": c["nights_eval"],
                "status_bucket": c["status_bucket"],
                "n_suggestion_cells": len(c["suggestions"]),
            })
        (LOGS / "last_changes_anonymous.json").write_text(
            json.dumps(digest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (LOGS / "last_run_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (LOGS / "last_call_log_anonymous.json").write_text(
            json.dumps(_CALLS, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        if args.deliver:
            DELIVER.mkdir(parents=True, exist_ok=True)
            (DELIVER / "00_summary.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (DELIVER / "01_changes_anonymous.json").write_text(
                json.dumps(digest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (DELIVER / "README.md").write_text(
                f"""# 只读订单监测

- pulled_at: {summary['pulled_at']}
- 仅 GET；禁止写价
- 变化数: {summary['n_changes']}（无姓名/电话/listing id）
- 执行价对照：临时 22–30 冻表（若有）；动态策略价尚未上线
- pending：进单保护时长、早恢复时刻与冲突裁决
""",
                encoding="utf-8",
            )
            files = sorted(p for p in DELIVER.iterdir() if p.is_file() and p.name != "SHA256SUMS.txt")
            lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in files]
            (DELIVER / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

        print(json.dumps({
            "pulled_at": summary["pulled_at"],
            "n_stays": summary["n_stays_scanned"],
            "n_changes": summary["n_changes"],
            "kinds": summary["change_kinds"],
            "writes": False,
        }, ensure_ascii=False))

        if summary["n_changes"] > 0:
            return 1
        return 0
    except AuthError as e:
        print("AUTH", e, file=sys.stderr)
        return 2
    except ApiError as e:
        print("API", e, file=sys.stderr)
        return 3
    except Exception as e:
        print("UNEXPECTED", type(e).__name__, e, file=sys.stderr)
        return 5
    finally:
        wipe()


if __name__ == "__main__":
    # belt-and-suspenders: refuse if someone passes write flags
    if any(a in ("--repair", "--write", "--post") for a in sys.argv[1:]):
        print("WRITE_FLAGS_FORBIDDEN", file=sys.stderr)
        raise SystemExit(5)
    raise SystemExit(main())
