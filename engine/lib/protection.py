"""On-order protection windows until next-day 08:00 Asia/Shanghai.

Execution caliber under the existing master policy (not a version bump):
protect a computed price against automatic rollback and duplicate recomputes;
do not freeze later justified judgments (new/date-change/inventory decrease, or
user-authorized specified cells). Morning 08:00 history recompute is unchanged.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

SH = timezone(timedelta(hours=8))


def now_sh_dt() -> datetime:
    return datetime.now(SH)


def protection_until_for_event(event_at: datetime | None = None) -> datetime:
    """Until next calendar day 08:00 Asia/Shanghai after the event timestamp.

    Kept for existing unit tests and any event-clock callers. New protection
    windows must use protection_until_for_stay_night: each stay night is
    protected until *that night's next day* 08:00, not the first morning
    after the order was placed.
    """
    t = event_at or now_sh_dt()
    if t.tzinfo is None:
        t = t.replace(tzinfo=SH)
    else:
        t = t.astimezone(SH)
    next_day = t.date() + timedelta(days=1)
    return datetime.combine(next_day, time(8, 0), tzinfo=SH)


def protection_until_for_stay_night(stay_date: str) -> datetime:
    """Protection for one stay night lasts until the next day 08:00 Asia/Shanghai."""
    d = date.fromisoformat(str(stay_date)[:10])
    return datetime.combine(d + timedelta(days=1), time(8, 0), tzinfo=SH)


def is_protected(until_iso: str, as_of: datetime | None = None) -> bool:
    as_of = as_of or now_sh_dt()
    until = datetime.fromisoformat(until_iso)
    if until.tzinfo is None:
        until = until.replace(tzinfo=SH)
    return as_of < until


class ProtectionStore:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"windows": {}, "updated_at": None}

    def load(self) -> "ProtectionStore":
        if self.path.is_file():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from .durable_json import atomic_write_json
        atomic_write_json(self.path, self.data)

    @staticmethod
    def key(stay_date: str, room_type: str) -> str:
        return f"{stay_date}|{room_type}"

    def mark_on_order(
        self,
        stay_dates: list[str],
        room_type: str,
        *,
        event_id: str,
        event_at: datetime | None = None,
        dry_run: bool = True,
    ) -> list[dict]:
        out = []
        windows = dict(self.data.get("windows") or {})
        for ds in stay_dates:
            until = protection_until_for_stay_night(ds)
            until_s = until.isoformat()
            k = self.key(ds, room_type)
            prev = windows.get(k) or {}
            # extend if new until is later; never shorten an already later window
            prev_until = prev.get("until")
            keep = until_s
            if prev_until and prev_until > until_s:
                keep = prev_until
            entry = {
                "stay_date": ds,
                "room_type": room_type,
                "until": keep,
                "event_id": event_id,
                "marked_at": (event_at or now_sh_dt()).isoformat(),
                "kind": "on_order",
            }
            windows[k] = entry
            out.append(entry)
        if not dry_run:
            self.data["windows"] = windows
            self.data["updated_at"] = now_sh_dt().isoformat()
            self.save()
        return out

    def active(self, stay_date: str, room_type: str, as_of: datetime | None = None) -> dict | None:
        w = (self.data.get("windows") or {}).get(self.key(stay_date, room_type))
        if not w:
            return None
        if is_protected(w["until"], as_of):
            return w
        return None

    def expired(self, stay_date: str, room_type: str, as_of: datetime | None = None) -> bool:
        w = (self.data.get("windows") or {}).get(self.key(stay_date, room_type))
        if not w:
            return True
        return not is_protected(w["until"], as_of)

# --- execution caliber under master policy (not a policy version bump) ---

MATERIAL_RECOMPUTE_KINDS = frozenset({"new", "date_change", "inventory_decrease"})
SILENT_UPDATE_KINDS = frozenset({"status_change", "updated"})
NOTIFY_ON_ORDER_KINDS = frozenset({"new", "date_change", "cancelled"})


def material_stay_fields(stay: dict) -> tuple[str, str, str, str]:
    """Identity used to decide whether a stay update is new evidence."""
    return (
        str(stay.get("status_bucket") or ""),
        str(stay.get("check_in") or stay.get("check_in_date") or ""),
        str(stay.get("check_out") or stay.get("check_out_date") or ""),
        str(stay.get("room_type") or ""),
    )


def should_notify_on_order(kind: str | None) -> bool:
    return (kind or "") in NOTIFY_ON_ORDER_KINDS


def gate_on_order_cell(
    *,
    kind: str,
    P_proposed: int,
    P_current: int | None,
    protected: bool,
    stay_date: str,
    today: str,
    user_override_match: bool = False,
) -> dict[str, Any]:
    """Protect a computed strategy price; do not freeze later justified judgments.

    Returns {allow_write, reason, notify}.
    """
    kind = kind or ""
    if user_override_match:
        return {
            "allow_write": True,
            "reason": "user_authorized_protection_override",
            "notify": True,
        }
    if kind in SILENT_UPDATE_KINDS or kind not in MATERIAL_RECOMPUTE_KINDS | {"cancelled"}:
        return {
            "allow_write": False,
            "reason": "immaterial_same_order_update",
            "notify": False,
        }
    if kind == "cancelled":
        return {
            "allow_write": False,
            "reason": "cancel_does_not_auto_discount",
            "notify": True,
        }
    # new / date_change / inventory_decrease
    if P_current is not None and int(P_proposed) < int(P_current):
        if stay_date == today:
            return {
                "allow_write": False,
                "reason": "same_day_no_markdown",
                "notify": True,
            }
        if protected:
            return {
                "allow_write": False,
                "reason": "protection_blocks_automatic_rollback",
                "notify": True,
            }
    if protected:
        return {
            "allow_write": True,
            "reason": "protected_recompute_uplift_or_hold_allowed",
            "notify": True,
        }
    return {
        "allow_write": True,
        "reason": "on_order_recompute_allowed",
        "notify": True,
    }


def parse_override_cells(override: Any) -> tuple[str, list[dict]]:
    """Accept a single authorized cell or a list of explicit cells; never an open grid."""
    if not isinstance(override, dict):
        raise RuntimeError("manual override payload must be an object")
    source = override.get("authorization_source")
    if not source or not isinstance(source, str):
        raise RuntimeError("manual override missing authorization_source")
    if "cells" in override:
        raw_cells = override["cells"]
        if not isinstance(raw_cells, list) or not raw_cells:
            raise RuntimeError("manual override cells must be a non-empty list")
    else:
        raw_cells = [{
            "stay_date": override.get("stay_date"),
            "room_type": override.get("room_type"),
            "P_before": override.get("P_before"),
            "P_after": override.get("P_after"),
        }]
    out: list[dict] = []
    seen: set[str] = set()
    for c in raw_cells:
        if not isinstance(c, dict):
            raise RuntimeError("manual override cell must be an object")
        ds, rt = c.get("stay_date"), c.get("room_type")
        pb, pa = c.get("P_before"), c.get("P_after")
        if (
            not ds or not rt
            or not isinstance(pb, int) or isinstance(pb, bool)
            or not isinstance(pa, int) or isinstance(pa, bool)
            or pb <= 0 or pa <= 0
        ):
            raise RuntimeError("manual override cell missing stay_date/room_type/P_before/P_after")
        key = f"{ds}|{rt}"
        if key in seen:
            raise RuntimeError("manual override duplicate cell:" + key)
        seen.add(key)
        out.append({"stay_date": ds, "room_type": rt, "P_before": int(pb), "P_after": int(pa)})
    return str(source), out


def validate_manual_override(artifact: dict, authorization_source: str | None = None) -> dict | None:
    override = artifact.get("user_authorized_protection_override")
    if not authorization_source:
        if override:
            raise RuntimeError("manual override requires explicit CLI opt-in and authorization source")
        return None
    if artifact.get("trigger") != "manual_review":
        raise RuntimeError("manual override requires manual_review trigger")
    if not override:
        raise RuntimeError("authorization source provided but artifact has no user_authorized_protection_override")
    source, cells = parse_override_cells(override)
    if source != authorization_source:
        raise RuntimeError("authorization_source does not match artifact override")
    return {"authorization_source": source, "cells": cells}


def override_matches_cell(override: dict | None, stay_date: str, room_type: str, cur: int, P: int) -> bool:
    if not override:
        return False
    for c in override.get("cells") or []:
        if (
            c.get("stay_date") == stay_date
            and c.get("room_type") == room_type
            and int(c.get("P_before")) == int(cur)
            and int(c.get("P_after")) == int(P)
        ):
            return True
    return False
