#!/usr/bin/env python3
"""Cross-process sync for on-order pending + production cycle lease.

One Python flock for ALL pending/processed/claim/cycle mutations and writers.
The shell monitor mutex is a DIFFERENT inode, never a pipeline lock inherited
across exec. Re-entry applies only within the owning Python thread.

Cycle lease spans LLM→writer across CLI invocations. Do NOT steal a still-valid
lease just because a short timer fired; only reclaim after expiry + grace AND
no live write.lock.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

ROOT = Path(__file__).resolve().parents[1]

def _env_path(name: str, default: Path) -> Path:
    v = os.environ.get(name)
    return Path(v) if v else default

STATE = _env_path("HOSTEX_MONITOR_STATE", ROOT / "state")
LOCK_PATH = STATE / "on_order_pipeline.lock"
PENDING = STATE / "pending_on_order_changes.json"
PROCESSED = STATE / "processed_on_order_change_ids.json"
CLAIMS_DIR = STATE / "claims"
CYCLE_LEASE = STATE / "production_cycle_lease.json"
# Hostex auto-reprice write lock — do not steal cycle while a POST is in flight
_REPRICE_STATE = _env_path(
    "HOSTEX_REPRICE_STATE",
    Path("./engine/state"),
)
TRANSACTIONS = _REPRICE_STATE / "on_order_transactions.json"
WRITE_LOCK = _REPRICE_STATE / "write.lock"

SH = timezone(timedelta(hours=8))
PROCESSED_MAX = 4000
DEFAULT_CLAIM_LEASE_S = 900  # 15 min
DEFAULT_CYCLE_LEASE_S = 1200  # 20 min — covers LLM; renew explicitly
STALE_GRACE_S = 120  # after expiry, wait grace before steal
NEST = 0  # re-entrant depth for the owning thread only
_LOCK_FD = None
_LOCK_OWNER = None  # threading.get_ident() of flock holder
_THREAD_GATE = threading.RLock()  # serialize lock entry among threads before flock

KIND_MAP = {
    "new": "new",
    "date_change": "date_change",
    "cancelled": "cancelled",
    "status_change": "status_change",
    "updated": "status_change",
}


def now_sh() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai")


def now_dt() -> datetime:
    return datetime.now(SH)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception as e:
        raise RuntimeError("corrupt ownership state: refusing reclaim") from e


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique tmp per call — avoid cross-thread clobber of the same *.json.tmp name.
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
    try:
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
        dfd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def pipeline_lock(blocking: bool = True, timeout_s: float = 180.0) -> Iterator[None]:
    """Cross-process flock + same-thread re-entry. Other threads must wait (not NEST-skip)."""
    global NEST, _LOCK_FD, _LOCK_OWNER
    if fcntl is None:
        raise RuntimeError("fcntl unavailable")
    tid = threading.get_ident()
    if NEST > 0 and _LOCK_OWNER == tid:
        NEST += 1
        try:
            yield
        finally:
            NEST -= 1
        return

    # Threads serialize entry so only one thread holds the flock fd at a time.
    acquired_gate = _THREAD_GATE.acquire(timeout=timeout_s if blocking else 0)
    if not acquired_gate:
        raise TimeoutError(f"pipeline_lock thread gate busy: {LOCK_PATH}")
    try:
        # Re-check re-entry after gate (same thread could be nested via gate? no — nested skips gate)
        STATE.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o600)
        flags = fcntl.LOCK_EX | fcntl.LOCK_NB
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fd, flags)
                break
            except BlockingIOError:
                if not blocking or time.monotonic() > deadline:
                    os.close(fd)
                    raise TimeoutError(f"pipeline_lock busy: {LOCK_PATH}")
                time.sleep(0.05)
        _LOCK_FD = fd
        _LOCK_OWNER = tid
        NEST = 1
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, f"pid={os.getpid()} tid={tid} nest=1 ts={time.time()}\n".encode())
            yield
        finally:
            NEST = 0
            _LOCK_OWNER = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
                _LOCK_FD = None
    finally:
        _THREAD_GATE.release()


# ----- pending / processed (must call under pipeline_lock) -----

def load_pending_unlocked() -> list:
    if not PENDING.is_file():
        return []
    try:
        data = json.loads(PENDING.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError("corrupt durable queue: refusing overwrite") from e
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list) or any(not isinstance(x, dict) or not x.get("change_id") for x in items):
        raise RuntimeError("invalid pending schema")
    return items


def save_pending_unlocked(items: list) -> None:
    atomic_write_json(
        PENDING,
        {
            "version": 1,
            "updated_at": now_sh(),
            "items": items,
            "note": "Durable pending; all mutations under on_order_pipeline.lock",
        },
    )


def load_processed_unlocked() -> list[str]:
    if not PROCESSED.is_file():
        return []
    try:
        data = json.loads(PROCESSED.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError("corrupt durable queue: refusing overwrite") from e
    ids = data.get("change_ids") if isinstance(data, dict) else data
    if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids):
        raise RuntimeError("invalid processed schema")
    return ids


def save_processed_unlocked(ids: list[str]) -> None:
    atomic_write_json(PROCESSED, {"change_ids": ids, "updated_at": now_sh()})


def merge_pending_items(existing: list, new_items: list) -> list:
    by_id: dict[str, dict] = {}
    for it in existing:
        cid = it.get("change_id")
        if cid:
            by_id[str(cid)] = it
    for it in new_items:
        cid = it.get("change_id")
        if cid:
            by_id[str(cid)] = it
    return list(by_id.values())


def append_pending_items(new_items: list) -> list:
    """Monitor path: merge new changes into pending under lock."""
    with pipeline_lock():
        merged = merge_pending_items(load_pending_unlocked(), new_items)
        save_pending_unlocked(merged)
        return merged


# ----- claims -----

def _claim_path(change_id: str) -> Path:
    safe = change_id.replace(":", "_").replace("/", "_")
    return CLAIMS_DIR / f"{safe}.claim.json"


def _read_claim(change_id: str) -> dict | None:
    path = _claim_path(change_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("owner_token") or not _parse_iso(data.get("expires_at")):
            raise RuntimeError("invalid claim schema")
        return data
    except Exception as e:
        raise RuntimeError("corrupt ownership state: refusing reclaim") from e


def _claim_valid(claim: dict | None, now: datetime | None = None) -> bool:
    if not claim:
        return False
    now = now or now_dt()
    exp = _parse_iso(claim.get("expires_at"))
    if not exp:
        return False
    return exp > now


def claim_change(
    change_id: str,
    owner_token: str,
    lease_s: int = DEFAULT_CLAIM_LEASE_S,
    cycle_owner: str | None = None,
) -> dict:
    """Under lock: refuse if processed, missing from pending, or other valid claim."""
    with pipeline_lock():
        cycle = load_cycle_unlocked()
        if cycle and (not _cycle_valid(cycle) or cycle.get("owner_token") != (cycle_owner or owner_token)):
            return {"ok": False, "error": "not_valid_cycle_owner"}
        tx = load_transactions_unlocked()
        if tx.get("active") and tx["active"] != change_id:
            return {"ok": False, "error": "recover_active_event_first", "active": tx["active"]}
        processed = set(load_processed_unlocked())
        if change_id in processed:
            return {"ok": False, "error": "already_processed", "change_id": change_id}
        pending = load_pending_unlocked()
        if not any(it.get("change_id") == change_id for it in pending):
            return {"ok": False, "error": "not_in_pending", "change_id": change_id}
        existing = _read_claim(change_id)
        now = now_dt()
        if _claim_valid(existing, now):
            if existing and existing.get("owner_token") == owner_token:
                # renew same owner
                exp = now + timedelta(seconds=lease_s)
                existing["expires_at"] = _iso(exp)
                existing["renewed_at"] = _iso(now)
                atomic_write_json(_claim_path(change_id), existing)
                return {"ok": True, "claimed": change_id, "renewed": True, "expires_at": existing["expires_at"]}
            return {
                "ok": False,
                "error": "claim_busy",
                "change_id": change_id,
                "expires_at": (existing or {}).get("expires_at"),
            }
        # expired or missing — reclaim (bounded lease, not pid-based)
        CLAIMS_DIR.mkdir(parents=True, exist_ok=True)
        exp = now + timedelta(seconds=lease_s)
        body = {
            "change_id": change_id,
            "owner_token": owner_token,
            "cycle_owner": cycle_owner or owner_token,
            "acquired_at": _iso(now),
            "renewed_at": _iso(now),
            "expires_at": _iso(exp),
            "lease_s": lease_s,
        }
        atomic_write_json(_claim_path(change_id), body)
        return {"ok": True, "claimed": change_id, "expires_at": body["expires_at"]}


def renew_claim(change_id: str, owner_token: str, lease_s: int = DEFAULT_CLAIM_LEASE_S) -> dict:
    with pipeline_lock():
        cycle = load_cycle_unlocked()
        if cycle and (not _cycle_valid(cycle) or cycle.get("owner_token") != owner_token):
            return {"ok": False, "error": "not_valid_cycle_owner"}
        existing = _read_claim(change_id)
        if not existing or existing.get("owner_token") != owner_token:
            return {"ok": False, "error": "not_owner_or_missing"}
        now = now_dt()
        if not _claim_valid(existing, now) and ( _parse_iso(existing.get("expires_at")) or now) < now - timedelta(seconds=STALE_GRACE_S):
            # too stale — must re-claim
            return {"ok": False, "error": "claim_expired"}
        exp = now + timedelta(seconds=lease_s)
        existing["expires_at"] = _iso(exp)
        existing["renewed_at"] = _iso(now)
        atomic_write_json(_claim_path(change_id), existing)
        return {"ok": True, "renewed": change_id, "expires_at": existing["expires_at"]}


def release_claim(change_id: str, owner_token: str) -> dict:
    with pipeline_lock():
        existing = _read_claim(change_id)
        if existing and existing.get("owner_token") != owner_token:
            return {"ok": False, "error": "not_owner"}
        _claim_path(change_id).unlink(missing_ok=True)
        return {"ok": True, "released": change_id}


def mark_done(
    change_id: str,
    owner_token: str,
    require_write_result: Path | None = None,
) -> dict:
    """Crash-safe: verify owner → optional write-ok gate → processed first → pending remove → drop claim.

    Partial POST failure: pass require_write_result JSON with n_fail>0 or posted false → refuse mark-done.
    """
    if require_write_result is not None:
        try:
            wr = json.loads(Path(require_write_result).read_text(encoding="utf-8"))
        except Exception as e:
            return {"ok": False, "error": "write_result_unreadable", "detail": str(e)}
        # Accept either writer summary or nested write block
        write = wr.get("write") if isinstance(wr.get("write"), dict) else wr
        n_fail = int(write.get("n_fail") or 0)
        if n_fail > 0:
            return {"ok": False, "error": "partial_post_failure_not_marking_done", "n_fail": n_fail}
        if wr.get("posted") is False and wr.get("live_flag"):
            return {"ok": False, "error": "live_not_posted"}

    with pipeline_lock():
        existing = _read_claim(change_id)
        # Allow mark-done if claim owned OR (no claim but still in pending and caller is cycle owner)
        cycle = load_cycle_unlocked()
        is_cycle_owner = bool(cycle and cycle.get("owner_token") == owner_token and _cycle_valid(cycle))
        if cycle and not is_cycle_owner:
            return {"ok": False, "error": "not_valid_cycle_owner"}
        if existing:
            if existing.get("owner_token") != owner_token or not _claim_valid(existing):
                return {"ok": False, "error": "not_claim_owner"}
        elif not is_cycle_owner:
            return {"ok": False, "error": "no_claim_and_not_cycle_owner"}

        # Validate both stores BEFORE the first durable mutation.
        pending = load_pending_unlocked()
        item = next((x for x in pending if x.get("change_id") == change_id), None)
        if is_cycle_owner and item and build_event(item)["kind"] != "cancelled":
            nights = item.get("nights_eval") or []
            if nights:  # all dates require a durable success receipt (no window bypass)
                record = load_transactions_unlocked()["events"].get(change_id)
                if not record or record.get("status") != "done":
                    return {"ok": False, "error": "no_durable_success_receipt"}
                if record.get("summary", {}).get("write", {}).get("n_fail", 0):
                    return {"ok": False, "error": "receipt_has_failures"}
        # 1) processed first (idempotent)
        ids = load_processed_unlocked()
        if change_id not in ids:
            ids.append(change_id)
            save_processed_unlocked(ids)
        # 2) re-read pending and remove
        left = [it for it in pending if it.get("change_id") != change_id]
        save_pending_unlocked(left)
        # 3) drop claim
        _claim_path(change_id).unlink(missing_ok=True)
        return {"ok": True, "marked": change_id, "pending_left": len(left)}


# ----- production cycle lease -----

def load_cycle_unlocked() -> dict | None:
    if not CYCLE_LEASE.is_file():
        return None
    try:
        data = json.loads(CYCLE_LEASE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("owner_token") or not _parse_iso(data.get("expires_at")):
            raise RuntimeError("invalid cycle schema")
        return data
    except Exception as e:
        raise RuntimeError("corrupt ownership state: refusing reclaim") from e


def _cycle_valid(lease: dict | None, now: datetime | None = None) -> bool:
    if not lease:
        return False
    now = now or now_dt()
    exp = _parse_iso(lease.get("expires_at"))
    if not exp:
        return False
    return exp > now


def _write_lock_held() -> bool:
    if not WRITE_LOCK.exists():
        return False
    try:
        pid = int(WRITE_LOCK.read_text().split("pid=", 1)[1].split()[0])
        if pid <= 0:
            return True
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False  # WriteLock will recover under its stable guard flock
    except FileNotFoundError:
        return False
    except (ValueError, IndexError, PermissionError):
        return True  # ambiguous => fail closed, never age-steal



def cycle_acquire(owner_token: str, lease_s: int = DEFAULT_CYCLE_LEASE_S, routine: str = "") -> dict:
    with pipeline_lock():
        now = now_dt()
        cur = load_cycle_unlocked()
        if _cycle_valid(cur, now):
            if cur and cur.get("owner_token") == owner_token:
                exp = now + timedelta(seconds=lease_s)
                cur["expires_at"] = _iso(exp)
                cur["renewed_at"] = _iso(now)
                atomic_write_json(CYCLE_LEASE, cur)
                return {"ok": True, "acquired": True, "renewed": True, "expires_at": cur["expires_at"], "owner_token": owner_token}
            return {
                "ok": False,
                "error": "cycle_busy",
                "holder": "other",
                "expires_at": (cur or {}).get("expires_at"),
            }
        # expired — only steal after grace AND no write.lock (never concurrent write steal)
        if cur and _parse_iso(cur.get("expires_at")):
            exp = _parse_iso(cur.get("expires_at"))
            assert exp is not None
            if now < exp + timedelta(seconds=STALE_GRACE_S):
                return {"ok": False, "error": "cycle_grace_wait", "expires_at": cur.get("expires_at")}
        if _write_lock_held():
            return {"ok": False, "error": "write_lock_held_cannot_steal_cycle"}
        exp = now + timedelta(seconds=lease_s)
        body = {
            "owner_token": owner_token,
            "acquired_at": _iso(now),
            "renewed_at": _iso(now),
            "expires_at": _iso(exp),
            "lease_s": lease_s,
            "routine": routine or "",
        }
        atomic_write_json(CYCLE_LEASE, body)
        return {"ok": True, "acquired": True, "expires_at": body["expires_at"], "owner_token": owner_token}


def cycle_renew(owner_token: str, lease_s: int = DEFAULT_CYCLE_LEASE_S) -> dict:
    with pipeline_lock():
        cur = load_cycle_unlocked()
        if not cur or cur.get("owner_token") != owner_token:
            return {"ok": False, "error": "not_cycle_owner"}
        now = now_dt()
        # allow renew slightly past expiry for same owner (bounded) but not past grace
        exp_old = _parse_iso(cur.get("expires_at"))
        if exp_old and now > exp_old + timedelta(seconds=STALE_GRACE_S):
            return {"ok": False, "error": "cycle_expired_reacquire"}
        exp = now + timedelta(seconds=lease_s)
        cur["expires_at"] = _iso(exp)
        cur["renewed_at"] = _iso(now)
        atomic_write_json(CYCLE_LEASE, cur)
        return {"ok": True, "renewed": True, "expires_at": cur["expires_at"]}


def cycle_release(owner_token: str) -> dict:
    with pipeline_lock():
        cur = load_cycle_unlocked()
        if cur and cur.get("owner_token") != owner_token:
            return {"ok": False, "error": "not_cycle_owner"}
        CYCLE_LEASE.unlink(missing_ok=True)
        return {"ok": True, "released": True}


def cycle_check(owner_token: str) -> dict:
    with pipeline_lock():
        cur = load_cycle_unlocked()
        if not _cycle_valid(cur):
            return {"ok": False, "error": "no_valid_cycle"}
        if cur and cur.get("owner_token") != owner_token:
            return {"ok": False, "error": "not_cycle_owner", "expires_at": cur.get("expires_at")}
        return {"ok": True, "owner_token": owner_token, "expires_at": (cur or {}).get("expires_at")}


def build_event(it: dict) -> dict:
    kind = KIND_MAP.get(str(it.get("change_kind") or ""), "status_change")
    if it.get("status_bucket") == "cancelled":
        kind = "cancelled"  # even a first-seen cancelled stay must never enter live pricing
    change_id = str(it.get("change_id") or "")
    # CRITICAL: event_id must be unique per change, not stay_key
    ev = {
        "kind": kind,
        "event_id": change_id or str(it.get("stay_key") or "anon"),
        "change_id": change_id,
        "stay_key": str(it.get("stay_key") or ""),
        "room_type": it["room_type"],
        "check_in": it["check_in"],
        "check_out": it["check_out"],
        "channel_type": it.get("channel_type") or "",
        "nights_eval": list(it.get("nights_eval") or []),
        "source": "canonical_monitor_pending",
        "note": "event_id=change_id; not from Hostex webhook payload; prices from live ledger not hardcode",
    }
    if it.get("order_created_at"):
        ev["order_created_at"] = it.get("order_created_at")
    if it.get("order_booked_at"):
        ev["order_booked_at"] = it.get("order_booked_at")
    if kind == "date_change":
        ev["check_in_before"] = it.get("check_in_before") or it["check_in"]
        ev["check_out_before"] = it.get("check_out_before") or it["check_out"]
    if kind == "cancelled":
        ev["check_in_before"] = it.get("check_in_before") or it["check_in"]
        ev["check_out_before"] = it.get("check_out_before") or it["check_out"]
    return ev


def list_open() -> dict:
    with pipeline_lock():
        processed = set(load_processed_unlocked())
        items = [it for it in load_pending_unlocked() if it.get("change_id") not in processed]
        active = load_transactions_unlocked().get("active")
        items.sort(key=lambda x: 0 if x.get("change_id") == active else 1)
        return {"n_open": len(items), "active_recovery_event": active, "items": items}


def load_transactions_unlocked() -> dict:
    if not TRANSACTIONS.exists():
        return {"events": {}, "active": None}
    tx = json.loads(TRANSACTIONS.read_text(encoding="utf-8"))
    if not isinstance(tx, dict) or not isinstance(tx.get("events"), dict) or "active" not in tx:
        raise RuntimeError("corrupt transaction journal")
    if tx["active"] and (tx["active"] not in tx["events"] or tx["events"][tx["active"]].get("status") != "prepared"):
        raise RuntimeError("invalid active transaction")
    return tx


def _after_fork_child():
    # Never mistake a fork-inherited Python nesting counter for child ownership.
    global NEST, _LOCK_FD, _LOCK_OWNER, _THREAD_GATE
    if _LOCK_FD is not None:
        os.close(_LOCK_FD)  # Do NOT LOCK_UN: parent's OFD is still held there.
    NEST = 0
    _LOCK_FD = None
    _LOCK_OWNER = None
    _THREAD_GATE = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_child)
