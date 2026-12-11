"""GET-only Hostex client for preview. POST hard-blocked."""
from __future__ import annotations

import json
import ssl
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .constants import BASE, TOKEN_FALLBACK, TOKEN_PATH

ALLOWED = {"/reservations", "/room_types", "/availabilities", "/properties", "/listings"}
# calendar read uses POST /listings/calendar on Hostex — treat carefully:
# Official Hostex China uses POST for calendar *query* (read). Parent forbade POST 写价.
# We avoid POST entirely this round; prefer last deliverable CSV + GET availabilities/reservations.
# If live channel prices needed without POST calendar, use prior verify CSV + optional GET listings.

_TOKEN = None
CALLS: list[dict] = []


class AuthError(Exception):
    pass


class ApiError(Exception):
    pass


def load_token() -> None:
    global _TOKEN
    p = Path(TOKEN_PATH) if Path(TOKEN_PATH).is_file() else Path(TOKEN_FALLBACK)
    if not p.is_file():
        raise AuthError("token missing")
    _TOKEN = p.read_text(encoding="utf-8").strip()
    if not _TOKEN:
        raise AuthError("token empty")


def wipe() -> None:
    global _TOKEN
    _TOKEN = None


def api_get(path: str, query: dict | None = None, timeout: int = 90) -> dict:
    if path not in ALLOWED:
        raise ApiError(f"blocked path {path}")
    url = BASE + path + (("?" + urlencode(query, doseq=True)) if query else "")
    req = Request(
        url,
        method="GET",
        headers={
            "Hostex-Access-Token": _TOKEN,
            "Accept": "application/json",
            "User-Agent": "keyi-auto-reprice-2230-readonly/20261119",
        },
    )
    t0 = time.time()
    try:
        with urlopen(req, context=ssl.create_default_context(), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            http_status = resp.status
    except HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        http_status = e.code
    except URLError as e:
        raise ApiError(f"network {e}") from e
    parsed = json.loads(raw)
    ok = http_status == 200 and parsed.get("error_code") == 200
    CALLS.append({"method": "GET", "path": path, "http_status": http_status, "ok": ok, "elapsed_s": round(time.time() - t0, 3)})
    if http_status == 401 or parsed.get("error_code") == 401:
        raise AuthError(path)
    if not ok:
        raise ApiError(f"{path} http={http_status} ec={parsed.get('error_code')} em={parsed.get('error_msg')}")
    return parsed
