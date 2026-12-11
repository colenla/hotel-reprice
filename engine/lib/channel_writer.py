"""Gated channel price writer — Meituan/Ctrip full P, TikTok half. Mockable transport."""
from __future__ import annotations

import json
import ssl
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .date_scope import valid_stay_date
from .constants import (
    BASE,
    CHANNELS_FULL_P,
    CHANNELS_HALF,
    MAP_PATH,
    MIN_STEP,
    TT_PATH,
    TOKEN_FALLBACK,
    TOKEN_PATH,
    WRITE_DATE_HI,
    WRITE_DATE_LO,
)
from .chaotuan import (
    chaotuan_listing_keys,
    hangpai_targets,
    is_chaotuan_id,
    skip_record,
)

SH = timezone(timedelta(hours=8))
MAX_PRICE_RANGES_PER_POST = 5  # Hostex may return 200 after applying only a prefix of a long prices[]


def now_sh() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def half(p: int) -> int:
    return int(round(float(p) / 2))


def group_ranges(pairs: list[tuple[str, int]]) -> list[tuple[str, str, int]]:
    if not pairs:
        return []
    pairs = sorted(pairs)
    out = []
    a, p0 = pairs[0]
    b = a
    for d, p in pairs[1:]:
        prev = datetime.strptime(b, "%Y-%m-%d").date()
        cur = datetime.strptime(d, "%Y-%m-%d").date()
        if p == p0 and (cur - prev).days == 1:
            b = d
        else:
            out.append((a, b, p0))
            a, b, p0 = d, d, p
    out.append((a, b, p0))
    return out


class AuthError(Exception):
    pass


class ApiError(Exception):
    pass


Transport = Callable[[str, str, dict | None], dict]


def default_transport_factory(token: str) -> Transport:
    def transport(method: str, path: str, body: dict | None = None) -> dict:
        allowed = {
            ("POST", "/listings/prices"),
            ("POST", "/listings/calendar"),
        }
        if (method, path) not in allowed:
            raise ApiError(f"blocked {method} {path}")
        if path in ("/listings/inventories", "/listings/restrictions") or "webhook" in path:
            raise ApiError("forbidden path")
        url = BASE + path
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Hostex-Access-Token": token,
            "Accept": "application/json",
            "User-Agent": "keyi-auto-reprice-live/20261119",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        last = None
        for attempt in range(1, 5):
            try:
                req = Request(url, data=data, method=method, headers=headers)
                with urlopen(req, context=ssl.create_default_context(), timeout=90) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    http_status = resp.status
                parsed = json.loads(raw)
                if token and isinstance(parsed.get("error_msg"), str) and token in parsed["error_msg"]:
                    parsed["error_msg"] = "***"
                parsed["_http_status"] = http_status
                return parsed
            except HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = {"error_code": e.code, "error_msg": str(e)}
                parsed["_http_status"] = e.code
                return parsed
            except (URLError, ssl.SSLError, TimeoutError, ConnectionError) as e:
                last = e
                time.sleep(1.2 * attempt)
        raise ApiError(f"network after retries: {last}")

    return transport


def load_token() -> str:
    p = Path(TOKEN_PATH) if Path(TOKEN_PATH).is_file() else Path(TOKEN_FALLBACK)
    if not p.is_file():
        raise AuthError("token missing")
    t = p.read_text(encoding="utf-8").strip()
    if not t:
        raise AuthError("token empty")
    return t


def build_targets() -> dict[str, list[tuple[str, str, str]]]:
    listing_map = json.loads(Path(MAP_PATH).read_text(encoding="utf-8"))
    tt = json.loads(Path(TT_PATH).read_text(encoding="utf-8"))
    targets: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for it in listing_map:
        ch, rt, lid = it["channel_type"], it["room_type"], str(it["listing_id"])
        if ch == "zhukeyun":
            continue
        if ch in CHANNELS_FULL_P:
            targets[rt].append((ch, lid, "full"))
    for it in tt.get("listings") or []:
        targets[it["room_type"]].append(("tiktok", str(it["listing_id"]), "half"))
    for rt, tlist in targets.items():
        chs = [c for c, _, _ in tlist]
        if chs.count("meituan_hotel") < 1 or chs.count("ctrip") != 1 or chs.count("tiktok") != 1:
            raise ApiError(f"bad targets for {rt}: {chs}")
    return targets


def _reference_live_price(
    cell: dict,
    live_meituan: dict[tuple[str, str], int | None] | None,
) -> int | None:
    """Best available current hangpai/strategy price for min-step / same-price skip."""
    ds, rt = cell["stay_date"], cell["room_type"]
    live = (live_meituan or {}).get((ds, rt))
    if live is not None:
        return int(live)
    for k in ("P_live", "P_live_observed", "P_current_strategy", "P_previous_target"):
        if cell.get(k) is not None:
            return int(cell[k])
    return None


def filter_cells_for_write(
    cells: list[dict],
    *,
    live_meituan: dict[tuple[str, str], int | None] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Return (to_write, skipped). Cells need stay_date, room_type, P_proposed.

    Skip when the proposed P is already the current price, or |live-P| < MIN_STEP.
    Current price may come from live_meituan or from cell fields (P_live /
    P_live_observed / P_current_strategy / P_previous_target) so a hold at the
    existing hangpai is not re-POSTed just because --live-meituan-json was omitted.
    """
    to_write, skipped = [], []
    for c in cells:
        ds, rt, P = c["stay_date"], c["room_type"], int(c["P_proposed"])
        if not (valid_stay_date(ds)):
            skipped.append({**c, "skip_reason": "invalid_stay_date"})
            continue
        live = _reference_live_price(c, live_meituan)
        if live is not None and int(live) == P:
            skipped.append({**c, "skip_reason": "same_as_current_price", "P_live": live})
            continue
        if live is not None and abs(int(live) - P) < MIN_STEP:
            skipped.append({**c, "skip_reason": f"within_min_step_{MIN_STEP}", "P_live": live})
            continue
        to_write.append(c)
    return to_write, skipped


def listing_result_key(channel_type: str, listing_id: str) -> str:
    return f"{channel_type}:{listing_id}"


def execute_writes(
    cells: list[dict],
    *,
    live: bool,
    transport: Transport | None = None,
    audit_path: Path | None = None,
    skip_ok_keys: set[str] | None = None,
    exclude_listing_keys: set[str] | None = None,
) -> dict[str, Any]:
    """POST prices when live=True. Never writes zhukeyun/ministore/inventory.

    skip_ok_keys: listing keys (channel:listing_id) already accepted by API on a
    prior attempt for this frozen transaction. Those listings are not re-POSTed;
    they count as ok and are echoed in results with reused=True.
    exclude_listing_keys: listings that must not be POSTed at all (e.g. authorized
    超团 exclusions). They are omitted from the request list; not counted as
    success, reuse, or failure.
    """
    if not live:
        return {
            "live": False,
            "posted": False,
            "n_requests": 0,
            "n_ok": 0,
            "n_fail": 0,
            "results": [],
            "ok_keys": [],
            "note": "dry_run_no_post",
        }
    if transport is None:
        token = load_token()
        transport = default_transport_factory(token)
        is_mock = False
    else:
        token = None
        is_mock = type(transport).__name__ == "MockTransport"

    targets = build_targets()
    per_listing: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    for c in cells:
        ds, rt, P = c["stay_date"], c["room_type"], int(c["P_proposed"])
        if not (valid_stay_date(ds)):
            continue
        for ch, lid, mode in targets[rt]:
            price = P if mode == "full" else half(P)
            per_listing[(ch, lid)].append((ds, price))

    skip = set(skip_ok_keys or [])
    # Always pre-exclude known 超团 listings: never POST, never retry, never
    # count as ok/fail. Callers may add extra keys; they cannot opt back in.
    exclude = set(exclude_listing_keys or []) | set(chaotuan_listing_keys())
    results = []
    for (ch, lid), pairs in sorted(per_listing.items()):
        assert ch != "zhukeyun"
        key = listing_result_key(ch, lid)
        ranges = group_ranges(pairs)
        if key in exclude:
            # Do not POST 超团 / explicitly excluded listings; do not fake success.
            continue
        if key in skip:
            results.append({
                "ts": now_sh(),
                "channel_type": ch,
                "listing_id_tail": lid[-4:],
                "listing_key": key,
                "ranges": [{"start": a, "end": b, "price": p} for a, b, p in ranges],
                "error_code": 200,
                "error_msg": "reused_prior_ok",
                "ok": True,
                "attempt": 0,
                "reused": True,
            })
            continue
        # Hostex /listings/prices has returned 200 after applying only a
        # prefix of a long prices array. Send short range batches instead.
        for off in range(0, max(len(ranges), 1) if False else len(ranges), MAX_PRICE_RANGES_PER_POST):
            chunk = ranges[off:off + MAX_PRICE_RANGES_PER_POST]
            if not chunk:
                continue
            body = {
                "channel_type": ch,
                "listing_id": lid,
                "prices": [{"start_date": a, "end_date": b, "price": int(p)} for a, b, p in chunk],
            }
            resp = transport("POST", "/listings/prices", body)
            ok = resp.get("error_code") == 200
            item = {
                "ts": now_sh(),
                "channel_type": ch,
                "listing_id_tail": lid[-4:],
                "listing_key": key,
                "ranges": [{"start": a, "end": b, "price": p} for a, b, p in chunk],
                "chunk_offset": off,
                "error_code": resp.get("error_code"),
                "error_msg": resp.get("error_msg"),
                "ok": ok,
                "attempt": 1,
                "reused": False,
            }
            if not ok:
                time.sleep(1.0)
                resp2 = transport("POST", "/listings/prices", body)
                item.update({
                    "attempt": 2,
                    "error_code": resp2.get("error_code"),
                    "error_msg": resp2.get("error_msg"),
                    "ok": resp2.get("error_code") == 200,
                    "retried": True,
                })
            results.append(item)
            if audit_path:
                audit_path.parent.mkdir(parents=True, exist_ok=True)
                audit_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
            if not is_mock:
                time.sleep(0.35)

    if token:
        token = None  # noqa: F841
    n_ok = sum(1 for x in results if x["ok"])
    n_fail = sum(1 for x in results if not x["ok"])
    by_listing: dict[str, list] = defaultdict(list)
    for x in results:
        if x.get("listing_key"):
            by_listing[x["listing_key"]].append(x)
    ok_keys = [k for k, xs in by_listing.items() if xs and all(x.get("ok") for x in xs)]
    return {
        "live": True,
        "posted": True,
        "n_requests": len([x for x in results if not x.get("reused")]),
        "n_ok": n_ok,
        "n_fail": n_fail,
        "results": results,
        "ok_keys": ok_keys,
    }


def fetch_calendar_quotes_for_cells(
    cells: list[dict],
    *,
    transport: Transport,
    skipped_listings: list[dict] | None = None,
) -> list[dict]:
    """Official Hostex calendar query (POST /listings/calendar is read).

    Known 超团 listings are skipped (not requested). A 403 on a known 超团
    listing is also recorded as a skip rather than failing the whole pull.
    Unknown listing failures still raise.
    """
    if not cells:
        return []
    targets = build_targets()
    dates = sorted({c["stay_date"] for c in cells})
    start, end = dates[0], dates[-1]
    room_types = sorted({c["room_type"] for c in cells})
    quotes: list[dict] = []
    for rt in room_types:
        for ch, lid, _mode in targets[rt]:
            lid = str(lid)
            if is_chaotuan_id(lid):
                rec = skip_record(rt, ch, lid)
                if skipped_listings is not None:
                    skipped_listings.append(rec)
                continue
            raw = transport(
                "POST",
                "/listings/calendar",
                {
                    "start_date": start,
                    "end_date": end,
                    "listings": [{"channel_type": ch, "listing_id": lid}],
                },
            )
            if raw.get("error_code") != 200:
                if is_chaotuan_id(lid) and raw.get("error_code") == 403:
                    rec = skip_record(rt, ch, lid, error_code=403, reason="known_chaotuan_403_skipped")
                    if skipped_listings is not None:
                        skipped_listings.append(rec)
                    continue
                raise ApiError(f"calendar read failed:{rt}:{ch}:{lid}:{raw.get('error_code')}")
            data = raw.get("data") or {}
            seq = (
                data.get("listings")
                or data.get("calendars")
                or data.get("days")
                or []
            )
            if isinstance(data, dict) and not seq and "listing_id" in data:
                seq = [data]
            if not isinstance(seq, list):
                continue
            for item in seq:
                if not isinstance(item, dict):
                    continue
                days = (
                    item.get("days")
                    or item.get("calendar")
                    or item.get("dates")
                    or ([item] if item.get("date") else [])
                )
                for d in days or []:
                    if not isinstance(d, dict):
                        continue
                    ds = str(d.get("date") or "")
                    if start <= ds <= end:
                        quotes.append({
                            "room_type": rt,
                            "channel_type": ch,
                            "listing_id": str(lid),
                            "stay_date": ds,
                            "price": d.get("price"),
                        })
    return quotes


def verify_official_readback(cells: list[dict], quotes: list[dict]) -> list[dict]:
    """Compare official calendar readback to intended sell/half P.

    Ctrip accepts exact sell P or existing ~0.88P net-band compatibility.
    This is official Hostex calendar only — not OTA frontend.
    """
    targets = build_targets()
    qm = {
        (q["channel_type"], str(q["listing_id"]), q["stay_date"]): q.get("price")
        for q in quotes
    }
    result = []
    for c in cells:
        P = int(c["P_proposed"])
        ok = True
        detail = []
        for ch, lid, mode in hangpai_targets(targets[c["room_type"]]):
            raw = qm.get((ch, str(lid), c["stay_date"]))
            v = float(raw) if raw is not None else None
            expected = half(P) if mode == "half" else P
            good = v is not None and (
                abs(v - expected) < 0.01
                or (ch == "ctrip" and abs(v - P * 0.88) <= max(3.0, P * 0.03))
            )
            ok = ok and good
            note = (
                "exact"
                if v == expected
                else (
                    "net_approx_0.88_compatible_not_frontend"
                    if good and ch == "ctrip"
                    else "mismatch"
                )
            )
            detail.append({
                "channel_type": ch,
                "listing_tail": str(lid)[-4:],
                "expected_sell_or_half": expected,
                "readback": v,
                "ok": bool(good),
                "note": note,
            })
        result.append({
            "stay_date": c["stay_date"],
            "room_type": c["room_type"],
            "P_effective": P,
            "ok": bool(ok),
            "channels": detail,
        })
    return result



class MockTransport:
    """In-memory mock for tests — no network."""

    def __init__(self):
        self.posts: list[dict] = []
        self.calendar: dict[tuple[str, str, str], float] = {}
        self.fail_once: set[str] = set()

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        if method == "POST" and path == "/listings/prices":
            ch = body["channel_type"]
            lid = str(body["listing_id"])
            key = f"{ch}:{lid}"
            if key in self.fail_once:
                self.fail_once.discard(key)
                return {"error_code": 500, "error_msg": "mock fail"}
            for pr in body.get("prices") or []:
                # Expand every night in [start, end] so official readback covers mid-range days.
                d0 = datetime.strptime(pr["start_date"], "%Y-%m-%d").date()
                d1 = datetime.strptime(pr["end_date"], "%Y-%m-%d").date()
                cur = d0
                while cur <= d1:
                    self.calendar[(ch, cur.isoformat(), lid)] = float(pr["price"])
                    cur = cur.fromordinal(cur.toordinal() + 1)
            self.posts.append({"channel_type": ch, "listing_id_tail": lid[-4:], "prices": body.get("prices")})
            return {"error_code": 200, "error_msg": "Done."}
        if method == "POST" and path == "/listings/calendar":
            # Return posted calendar prices for official readback tests.
            start = (body or {}).get("start_date")
            end = (body or {}).get("end_date")
            want = {(it.get("channel_type"), str(it.get("listing_id"))) for it in ((body or {}).get("listings") or [])}
            listings = []
            for (ch, ds, lid), price in sorted(self.calendar.items()):
                if want and (ch, str(lid)) not in want:
                    continue
                if start and ds < start:
                    continue
                if end and ds > end:
                    continue
                listings.append({
                    "channel_type": ch,
                    "listing_id": lid,
                    "days": [{"date": ds, "price": price}],
                })
            return {"error_code": 200, "data": {"listings": listings}}
        return {"error_code": 400, "error_msg": f"mock blocked {method} {path}"}
