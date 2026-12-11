"""Holiday calendar handling — design helpers only.

Authority: State Council annual notices. Local frozensets are NOT authority.
"""
from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True)
class HolidayCalendarMeta:
    calendar_id: str
    source: str
    published_at: str | None
    available: bool


def classify_day(
    *,
    iso_date: str,
    meta: HolidayCalendarMeta,
    official_holiday_dates: set[str] | None,
    adjusted_workdays: set[str] | None,
    adjusted_rest_days: set[str] | None,
) -> dict:
    if not meta.available or official_holiday_dates is None:
        return {
            "date": iso_date,
            "class": "unknown",
            "note": "holiday_data_unavailable; do not invent CNY/National-Day multipliers",
        }
    if adjusted_workdays and iso_date in adjusted_workdays:
        return {"date": iso_date, "class": "adjusted_workday", "note": "not a normal weekend"}
    if official_holiday_dates and iso_date in official_holiday_dates:
        return {"date": iso_date, "class": "statutory_holiday", "note": "from State Council calendar"}
    if adjusted_rest_days and iso_date in adjusted_rest_days:
        return {"date": iso_date, "class": "adjusted_rest_day", "note": "makeup rest; not generic weekend rule"}
    # weekday vs weekend left to caller using calendar, without implying holiday premium
    return {"date": iso_date, "class": "ordinary", "note": "no statutory mark"}
