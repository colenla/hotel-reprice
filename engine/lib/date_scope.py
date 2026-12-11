"""Unrestricted execution dates; finite data queries are not authorization gates."""
from __future__ import annotations
from datetime import date, datetime, timedelta, timezone


def valid_stay_date(value: str) -> bool:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except (ValueError, TypeError):
        return False


def query_range(start: str | None = None, end: str | None = None) -> tuple[str, str]:
    """Default read coverage matches monitor's 60-day forward horizon. Explicit dates unrestricted."""
    start = start or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    end = end or (date.fromisoformat(start) + timedelta(days=60)).isoformat()
    if not valid_stay_date(start) or not valid_stay_date(end) or start > end:
        raise ValueError("invalid_query_date_range")
    return start, end
