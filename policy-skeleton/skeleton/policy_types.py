"""Offline types: three-layer pricing + stays. No I/O."""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Literal

StayStatus = Literal["accepted", "cancelled", "denied", "wait_pay", "wait_accept", "timeout", "unknown"]
EventKind = Literal["reservation_created", "reservation_updated", "reservation_cancelled", "poll_diff"]


@dataclass(frozen=True)
class StaySnapshot:
    stay_key: str
    room_type: str
    check_in: str
    check_out: str
    status: StayStatus
    updated_at: str | None = None


@dataclass(frozen=True)
class InventoryCell:
    stay_date: str
    room_type: str
    available: int
    capacity: int


@dataclass(frozen=True)
class MonthlyAnchorCell:
    stay_date: str
    room_type: str
    P_base: int
    anchor_version: str
    holiday_calendar_id: str | None = None
    confidence: Literal["high", "medium", "low"] = "medium"
    missing_listed_history: bool = False


@dataclass(frozen=True)
class ApprovedTargetCell:
    """strategy_final — execution & reconcile reference (from LLM)."""
    stay_date: str
    room_type: str
    P_target: int
    strategy_version: str
    derived_from_anchor_version: str | None = None
    decision_id: str | None = None


@dataclass(frozen=True)
class LiveChannelPrice:
    stay_date: str
    room_type: str
    P_live: int
    channel_type: str = "meituan_hotel"


@dataclass
class EventBatch:
    event_id: str
    kind: EventKind
    stays_before: list[StaySnapshot]
    stays_after: list[StaySnapshot]


@dataclass(frozen=True)
class MonthlyAnchorGenerationMeta:
    month: str
    model_prompt_version: str
    listed_history_dataset_version: str
    holiday_source: str
    holiday_published_at: str | None
    holiday_data_available: bool
    anchor_version: str
    notes: tuple[str, ...] = ()
