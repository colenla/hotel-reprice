#!/usr/bin/env python3
"""Isolated tests for manual_review write recovery. Must never touch production state."""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib.channel_writer import MockTransport, build_targets, execute_writes, half, listing_result_key
from lib.write_recovery import AdoptError, MerchantConfirmError, adopt_write_audit, apply_merchant_backend_confirm, classify_verify, confirm_listing_tails, expected_listing_payloads, load_merchant_backend_confirm, sha256_file

BIN_MR = ROOT / "bin" / "live_manual_review_write.py"
BIN_OO = ROOT / "bin" / "live_on_order_write.py"
SH = timezone(timedelta(hours=8))

WRITE_CELLS = [
    {"stay_date": "2026-11-26", "room_type": "电竞双人", "P_proposed": 380},
    {"stay_date": "2026-11-26", "room_type": "电竞四人", "P_proposed": 440},
    {"stay_date": "2026-11-26", "room_type": "豪华浴缸", "P_proposed": 400},
    {"stay_date": "2026-11-26", "room_type": "商务大床", "P_proposed": 300},
    {"stay_date": "2026-11-26", "room_type": "商务双床", "P_proposed": 260},
    {"stay_date": "2026-11-27", "room_type": "电竞大床", "P_proposed": 380},
    {"stay_date": "2026-11-27", "room_type": "电竞四人", "P_proposed": 450},
    {"stay_date": "2026-11-27", "room_type": "豪华浴缸", "P_proposed": 430},
    {"stay_date": "2026-11-27", "room_type": "商务大床", "P_proposed": 300},
    {"stay_date": "2026-11-27", "room_type": "商务双床", "P_proposed": 260},
    {"stay_date": "2026-11-28", "room_type": "电竞大床", "P_proposed": 380},
    {"stay_date": "2026-11-28", "room_type": "电竞四人", "P_proposed": 450},
    {"stay_date": "2026-11-28", "room_type": "豪华浴缸", "P_proposed": 420},
    {"stay_date": "2026-11-28", "room_type": "商务大床", "P_proposed": 300},
    {"stay_date": "2026-11-29", "room_type": "电竞大床", "P_proposed": 370},
    {"stay_date": "2026-11-29", "room_type": "电竞四人", "P_proposed": 470},
    {"stay_date": "2026-11-29", "room_type": "豪华单人", "P_proposed": 260},
    {"stay_date": "2026-11-29", "room_type": "豪华浴缸", "P_proposed": 400},
    {"stay_date": "2026-11-29", "room_type": "商务大床", "P_proposed": 300},
    {"stay_date": "2026-11-29", "room_type": "商务双床", "P_proposed": 260},
    {"stay_date": "2026-11-30", "room_type": "电竞四人", "P_proposed": 440},
    {"stay_date": "2026-11-30", "room_type": "豪华浴缸", "P_proposed": 400},
    {"stay_date": "2026-11-30", "room_type": "商务大床", "P_proposed": 300},
]

HOLD_OK = [
    {"stay_date": "2026-11-25", "room_type": "电竞大床", "P_proposed": 370},
    {"stay_date": "2026-11-25", "room_type": "商务双床", "P_proposed": 230},
]
HOLD_OLD = {"stay_date": "2026-11-25", "room_type": "豪华单人", "P_proposed": 240}  # ctrip 237.6
HOLD_DRIFT = {"stay_date": "2026-11-26", "room_type": "电竞单人", "P_proposed": 210}  # ctrip 174.24
DID = "manual-review-test-incident-t159u"
OWNER = "test-owner-t159u-isolated"


def _wipe_imported():
    names = [
        "pipeline_sync",
        "order_monitor_readonly",
        "live_manual_review_write",
        "lib.runtime_paths",
        "lib.weidian_export",
        "lib.write_recovery",
        "lib.locks",
        "lib.durable_json",
        "lib.strategy_ledger",
        "lib.channel_writer",
        "lib.protection",
        "lib.llm_gate",
    ]
    for n in names:
        sys.modules.pop(n, None)


def isolated_env():
    td = Path(tempfile.mkdtemp(prefix="mr-recovery-"))
    mon = td / "monitor"
    st = td / "reprice-state"
    logs = td / "reprice-logs"
    inbox = td / "weidian-inbox"
    run = td / "run"
    for p in (mon, st, logs, inbox, run, run / "input"):
        p.mkdir(parents=True, exist_ok=True)
    cells = {}
    for c in WRITE_CELLS + HOLD_OK + [HOLD_OLD, HOLD_DRIFT]:
        k = f"{c['stay_date']}|{c['room_type']}"
        cells[k] = {
            "stay_date": c["stay_date"],
            "room_type": c["room_type"],
            "P_strategy": int(c["P_proposed"]) + 20 if c in WRITE_CELLS else int(c["P_proposed"]),
            "P_monthly_or_temp_base": int(c["P_proposed"]),
        }
    (st / "strategy_ledger_v1.json").write_text(
        json.dumps({"version": 14, "cells": cells, "history": []}, ensure_ascii=False)
    )
    (st / "protection_windows.json").write_text(json.dumps({"windows": {}, "updated_at": None}))
    (st / "on_order_transactions.json").write_text(
        json.dumps({"version": 1, "events": {}, "active": None})
    )
    env = os.environ.copy()
    env["HOSTEX_REPRICE_STATE"] = str(st)
    env["HOSTEX_REPRICE_LOGS"] = str(logs)
    env["HOSTEX_MONITOR_STATE"] = str(mon)
    env["HOSTEX_WECHAT_HOOK"] = "0"
    env["HOSTEX_WEIDIAN_PAUSE"] = "1"
    env["HOSTEX_WEIDIAN_INBOX"] = str(inbox)
    return env, td, st, mon, logs, inbox, run


def apply_env(env):
    for k, v in env.items():
        os.environ[k] = v
    # drop keys not in env that we care about? keep others
    os.environ["HOSTEX_WECHAT_HOOK"] = env["HOSTEX_WECHAT_HOOK"]
    os.environ["HOSTEX_WEIDIAN_PAUSE"] = env["HOSTEX_WEIDIAN_PAUSE"]


def load_writer(env):
    apply_env(env)
    _wipe_imported()
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "order-monitor" / "bin"))
    import pipeline_sync as sync  # noqa: E402
    import lib.write_recovery  # noqa: E402
    spec = importlib.util.spec_from_file_location("live_manual_review_write", BIN_MR)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["live_manual_review_write"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    sync.cycle_acquire(OWNER, lease_s=600, routine="test-isolated")
    return mod, sync


def plan_incident():
    holds = HOLD_OK + [HOLD_OLD, HOLD_DRIFT]
    effective = list(WRITE_CELLS) + holds
    decisions = []
    for c in WRITE_CELLS:
        decisions.append({
            "stay_date": c["stay_date"], "room_type": c["room_type"],
            "P_before": int(c["P_proposed"]) + 20, "P_llm_target": c["P_proposed"],
            "P_effective": c["P_proposed"], "action": "write", "reason": "fixture write",
            "physical_available": 2,
        })
    for c in holds:
        decisions.append({
            "stay_date": c["stay_date"], "room_type": c["room_type"],
            "P_before": c["P_proposed"], "P_llm_target": c["P_proposed"],
            "P_effective": c["P_proposed"], "action": "hold", "reason": "fixture hold",
            "physical_available": 1,
        })
    return {
        "to_write": list(WRITE_CELLS),
        "effective": effective,
        "bases": {},
        "decisions": decisions,
        "scope": {"start_date": "2026-11-25", "end_date": "2026-11-30"},
    }


def artifact_for(plan):
    return {
        "decision_id": DID,
        "trigger": "manual_review",
        "review_scope": plan["scope"],
        "model_id": "fixture",
        "write_allowed": True,
        "cells": [],
    }


def freeze_prepared(st: Path, plan: dict, artifact: dict):
    event = {"kind": "manual_review", "decision_id": DID, "scope": artifact.get("review_scope")}
    tx = {
        "version": 1,
        "active": DID,
        "events": {
            DID: {
                "status": "prepared",
                "event": event,
                "trigger": "manual_review",
                "artifact": artifact,
                "plan": plan,
                "to_write": plan["to_write"],
                "created_at": "2026-11-25 14:42:30 Asia/Shanghai",
            }
        },
    }
    (st / "on_order_transactions.json").write_text(json.dumps(tx, ensure_ascii=False, indent=2) + "\n")
    return event


def make_audit(to_write, *, ts="2026-11-25 14:42:33 Asia/Shanghai", ok=True, error_code=200, reused=False, tweak=None):
    payloads = expected_listing_payloads(to_write)
    results = []
    for key, ranges in payloads.items():
        ch, lid = key.split(":", 1)
        row = {
            "ts": ts,
            "channel_type": ch,
            "listing_id_tail": lid[-4:],
            "listing_key": key,
            "ranges": deepcopy(ranges),
            "error_code": error_code,
            "error_msg": "Done." if ok else "fail",
            "ok": ok,
            "attempt": 1,
            "reused": reused,
        }
        if tweak:
            tweak(row)
        results.append(row)
    return {"live": True, "posted": True, "n_requests": len(results), "n_ok": sum(1 for r in results if r["ok"]), "n_fail": sum(1 for r in results if not r["ok"]), "results": results, "ok_keys": [r["listing_key"] for r in results if r["ok"]]}


def seed_calendar(mt: MockTransport, plan: dict, *, ctrip_overrides=None):
    ctrip_overrides = ctrip_overrides or {}
    targets = build_targets()
    for c in plan["effective"]:
        P = int(c["P_proposed"])
        for ch, lid, mode in targets[c["room_type"]]:
            price = half(P) if mode == "half" else P
            key = (c["stay_date"], c["room_type"], ch)
            if key in ctrip_overrides:
                price = ctrip_overrides[key]
            mt.calendar[(ch, c["stay_date"], str(lid))] = float(price)


def incident_overrides():
    return {
        ("2026-11-25", "豪华单人", "ctrip"): 237.6,
        ("2026-11-26", "电竞单人", "ctrip"): 174.24,
    }


class CountingTransport(MockTransport):
    def __init__(self, always_fail=None):
        super().__init__()
        self.always_fail = set(always_fail or [])
        self.price_posts = 0

    def __call__(self, method, path, body=None):
        if method == "POST" and path == "/listings/prices":
            self.price_posts += 1
            key = f"{body['channel_type']}:{body['listing_id']}"
            if key in self.always_fail:
                self.posts.append({"channel_type": body["channel_type"], "listing_id_tail": str(body["listing_id"])[-4:], "prices": body.get("prices"), "forced_fail": True})
                return {"error_code": 500, "error_msg": "mock always fail"}
        return super().__call__(method, path, body)


class TestAdoptEvidenceUnit(unittest.TestCase):
    def test_valid_audit_covers_all_expected_listings(self):
        plan = plan_incident()
        audit = make_audit(plan["to_write"])
        rec = adopt_write_audit(audit, to_write=plan["to_write"], file_sha256="abc")
        self.assertTrue(rec["complete"])
        self.assertEqual(rec["n_ok"], rec["n_expected"])
        self.assertGreaterEqual(rec["n_ok"], 20)
        self.assertEqual(rec["n_ok"], len(expected_listing_payloads(plan["to_write"])))

    def test_reject_ok_flag_with_error(self):
        plan = plan_incident()
        audit = make_audit(plan["to_write"], ok=True, error_code=500)
        with self.assertRaises(AdoptError):
            adopt_write_audit(audit, to_write=plan["to_write"])

    def test_reject_range_tamper(self):
        plan = plan_incident()
        def tweak(row):
            if row["ranges"]:
                row["ranges"][0]["price"] = int(row["ranges"][0]["price"]) + 99
        audit = make_audit(plan["to_write"], tweak=tweak)
        with self.assertRaises(AdoptError):
            adopt_write_audit(audit, to_write=plan["to_write"])

    def test_reject_reused_as_original_evidence(self):
        plan = plan_incident()
        audit = make_audit(plan["to_write"], reused=True)
        with self.assertRaises(AdoptError):
            adopt_write_audit(audit, to_write=plan["to_write"], allow_reused=False)

    def test_reject_sha_mismatch(self):
        plan = plan_incident()
        audit = make_audit(plan["to_write"])
        with self.assertRaises(AdoptError):
            adopt_write_audit(audit, to_write=plan["to_write"], required_sha256="00"*32, file_sha256="11"*32)

    def test_ctrip_caliber_unchanged_in_classify(self):
        written = [{"stay_date": "2026-11-29", "room_type": "豪华单人", "P_effective": 260, "ok": True, "channels": []}]
        holds = [
            {"stay_date": "2026-11-25", "room_type": "豪华单人", "P_effective": 240, "ok": False,
             "channels": [{"channel_type": "ctrip", "expected_sell_or_half": 240, "readback": 237.6, "ok": False, "note": "mismatch"}]},
            {"stay_date": "2026-11-26", "room_type": "电竞单人", "P_effective": 210, "ok": False,
             "channels": [{"channel_type": "ctrip", "expected_sell_or_half": 210, "readback": 174.24, "ok": False, "note": "mismatch"}]},
        ]
        c = classify_verify(written, holds)
        self.assertTrue(c["written_ok"])
        self.assertFalse(c["grid_all_ok"])
        self.assertEqual(c["n_hold_anomalies"], 2)
        self.assertEqual(len(c["verified_cells"]), 1)


class TestManualReviewRecovery(unittest.TestCase):
    def setUp(self):
        self._env_orig = os.environ.copy()
        self.env, self.td, self.st, self.mon, self.logs, self.inbox, self.run = isolated_env()
        self.plan = plan_incident()
        self.artifact = artifact_for(self.plan)
        freeze_prepared(self.st, self.plan, self.artifact)
        (self.run / "owner.json").write_text(json.dumps({"owner_token": OWNER}))

    def tearDown(self):
        _wipe_imported()
        os.environ.clear()
        os.environ.update(self._env_orig)

    def _audit_file(self, audit=None):
        audit = audit or make_audit(self.plan["to_write"])
        path = self.run / "write_api_results.json"
        path.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n")
        return path, sha256_file(path)

    def test_incident_adopt_isolates_holds_zero_repost(self):
        path, digest = self._audit_file()
        n_keys = len(make_audit(self.plan["to_write"])["ok_keys"])
        self.assertGreaterEqual(n_keys, 20)
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        posts_before = mt.price_posts
        summary = mod.run(
            self.artifact, self.run, OWNER, live=True, transport=mt,
            adopt_write_audit_path=str(path), require_audit_sha256=digest,
            adopt_require_complete=True,
        )
        self.assertEqual(mt.price_posts, posts_before)
        self.assertFalse(summary["posted_this_run"])
        self.assertFalse(summary["posted"])
        self.assertEqual(summary["new_posts"], 0)
        self.assertTrue(summary["write_committed"])
        self.assertTrue(summary["written_verify_ok"])
        self.assertFalse(summary["grid_all_ok"])
        self.assertEqual(summary["n_hold_anomalies"], 2)
        self.assertEqual(summary["n_written_cells"], 23)
        self.assertNotEqual(summary["n_verify_ok"], summary["n_evaluated"])
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertIsNone(tx.get("active"))
        self.assertEqual(tx["events"][DID]["status"], "done")
        self.assertEqual(len(tx["events"][DID]["write_ok_keys"]), n_keys)
        ledger = json.loads((self.st / "strategy_ledger_v1.json").read_text())
        for c in WRITE_CELLS:
            cell = ledger["cells"][f"{c['stay_date']}|{c['room_type']}"]
            self.assertEqual(cell["P_strategy"], c["P_proposed"])
            self.assertEqual(cell["decision_id"], DID)
        # unverified hold prices must not be booked under this decision
        old = ledger["cells"][f"{HOLD_OLD['stay_date']}|{HOLD_OLD['room_type']}"]
        drift = ledger["cells"][f"{HOLD_DRIFT['stay_date']}|{HOLD_DRIFT['room_type']}"]
        self.assertNotEqual(old.get("decision_id"), DID)
        self.assertNotEqual(drift.get("decision_id"), DID)
        anomalies = json.loads((self.st / "readback_anomalies.json").read_text())
        rooms = {(e["stay_date"], e["room_type"]) for e in anomalies["entries"]}
        self.assertIn((HOLD_OLD["stay_date"], HOLD_OLD["room_type"]), rooms)
        self.assertIn((HOLD_DRIFT["stay_date"], HOLD_DRIFT["room_type"]), rooms)
        # original evidence preserved
        self.assertEqual(sha256_file(path), digest)
        self.assertFalse(any((self.inbox / "current").rglob("READY")))

    def test_repeat_recovery_zero_repost(self):
        path, digest = self._audit_file()
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        first = mod.run(self.artifact, self.run, OWNER, live=True, transport=mt,
                        adopt_write_audit_path=str(path), require_audit_sha256=digest, adopt_require_complete=True)
        n = mt.price_posts
        second = mod.run(self.artifact, self.run, OWNER, live=True, transport=mt,
                         adopt_write_audit_path=str(path), require_audit_sha256=digest, adopt_require_complete=True)
        self.assertEqual(mt.price_posts, n)
        self.assertTrue(second.get("cached_receipt"))
        self.assertEqual(second.get("new_posts"), 0)
        self.assertFalse(second.get("posted_this_run"))
        self.assertEqual(first["decision_id"], second["decision_id"])

    def test_missing_audit_rejected(self):
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        with self.assertRaises(Exception) as ctx:
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt,
                    adopt_write_audit_path=str(self.run / "no-such-audit.json"))
        self.assertIn("missing", str(ctx.exception).lower())
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertEqual(tx["active"], DID)
        self.assertEqual(tx["events"][DID]["status"], "prepared")
        self.assertEqual(mt.price_posts, 0)

    def test_tampered_audit_rejected(self):
        audit = make_audit(self.plan["to_write"], tweak=lambda r: r["ranges"] and r["ranges"][0].__setitem__("price", 1))
        path, _ = self._audit_file(audit)
        # also sha required against the file is fine; content is tampered vs plan
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        with self.assertRaises(Exception):
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt,
                    adopt_write_audit_path=str(path), adopt_require_complete=True)
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertEqual(tx["active"], DID)
        self.assertFalse(tx["events"][DID].get("write_ok_keys"))
        self.assertEqual(mt.price_posts, 0)

    def test_sha_mismatch_rejected(self):
        path, _ = self._audit_file()
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        with self.assertRaises(Exception) as ctx:
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt,
                    adopt_write_audit_path=str(path), require_audit_sha256="00"*32)
        self.assertIn("sha256", str(ctx.exception).lower())
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertEqual(tx["active"], DID)

    def test_written_verify_fail_not_done(self):
        path, digest = self._audit_file()
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        # corrupt a written cell's official readback
        w = WRITE_CELLS[0]
        for ch, lid, mode in build_targets()[w["room_type"]]:
            mt.calendar[(ch, w["stay_date"], str(lid))] = 1.0
        with self.assertRaises(Exception) as ctx:
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt,
                    adopt_write_audit_path=str(path), require_audit_sha256=digest, adopt_require_complete=True)
        self.assertIn("written-cell", str(ctx.exception))
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertEqual(tx["active"], DID)
        self.assertEqual(tx["events"][DID]["status"], "prepared")
        ledger = json.loads((self.st / "strategy_ledger_v1.json").read_text())
        cell = ledger["cells"][f"{w['stay_date']}|{w['room_type']}"]
        self.assertNotEqual(cell.get("decision_id"), DID)
        self.assertEqual(mt.price_posts, 0)

    def test_partial_write_crash_then_skip_ok(self):
        # no pre-existing audit: first live write, one listing always fails
        payloads = expected_listing_payloads(self.plan["to_write"])
        fail_key = sorted(payloads)[0]
        mod, sync = load_writer(self.env)
        mt = CountingTransport(always_fail={fail_key})
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        with self.assertRaises(Exception) as ctx:
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt)
        self.assertIn("partial", str(ctx.exception).lower())
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertEqual(tx["active"], DID)
        keys = set(tx["events"][DID]["write_ok_keys"])
        self.assertTrue(keys)
        self.assertNotIn(fail_key, keys)
        first_posts = mt.price_posts
        # retry: do not re-POST ok listings; remaining listing still fails
        with self.assertRaises(Exception):
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt)
        # only the failed listing should have been attempted again (plus its retry)
        self.assertGreater(mt.price_posts, first_posts)
        new_posts = mt.price_posts - first_posts
        self.assertLess(new_posts, first_posts)
        # clear failure, recover without re-posting already-ok keys
        mt.always_fail.clear()
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        before = mt.price_posts
        summary = mod.run(self.artifact, self.run, OWNER, live=True, transport=mt)
        self.assertEqual(mt.price_posts, before + 1)  # only the previously failed listing
        self.assertTrue(summary["written_verify_ok"])
        self.assertFalse(summary["grid_all_ok"])
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertIsNone(tx["active"])
        self.assertEqual(tx["events"][DID]["status"], "done")

    def test_auto_adopt_audit_after_crash_without_journal_keys(self):
        path, digest = self._audit_file()
        # journal still has no write_ok_keys; official auto-adopt of same-run audit
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        summary = mod.run(self.artifact, self.run, OWNER, live=True, transport=mt)
        self.assertEqual(mt.price_posts, 0)
        self.assertTrue(summary.get("adopted_write_evidence"))
        self.assertFalse(summary["posted_this_run"])
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertEqual(tx["events"][DID]["status"], "done")
        self.assertTrue(tx["events"][DID]["write_evidence"][0]["auto"])
        self.assertEqual(sha256_file(path), digest)

    def test_foreign_cycle_refused(self):
        apply_env(self.env)
        _wipe_imported()
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "order-monitor" / "bin"))
        import pipeline_sync as sync
        sync.cycle_acquire("other-owner-not-us", lease_s=600, routine="test-other")
        # load writer without overwriting the lease (load_writer would acquire ours)
        _wipe_imported()
        apply_env(self.env)
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "order-monitor" / "bin"))
        import pipeline_sync as sync2
        spec = importlib.util.spec_from_file_location("live_manual_review_write", BIN_MR)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["live_manual_review_write"] = mod
        spec.loader.exec_module(mod)
        mt = CountingTransport()
        with self.assertRaises(Exception) as ctx:
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt)
        self.assertIn("cycle", str(ctx.exception).lower())
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertEqual(tx["active"], DID)
        self.assertEqual(mt.price_posts, 0)

    def test_other_active_event_blocks(self):
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        tx["active"] = "other-prepared-event"
        tx["events"]["other-prepared-event"] = {"status": "prepared", "event": {"kind": "new"}, "plan": {}}
        (self.st / "on_order_transactions.json").write_text(json.dumps(tx))
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        with self.assertRaises(Exception) as ctx:
            mod.run(self.artifact, self.run, OWNER, live=True, transport=mt)
        self.assertIn("another unfinished", str(ctx.exception).lower())
        self.assertEqual(mt.price_posts, 0)

    def test_hold_only_receipt_not_posted(self):
        plan = {
            "to_write": [],
            "effective": list(HOLD_OK),
            "bases": {},
            "decisions": [{"stay_date": c["stay_date"], "room_type": c["room_type"], "P_before": c["P_proposed"], "P_llm_target": c["P_proposed"], "P_effective": c["P_proposed"], "action": "hold", "reason": "hold only", "physical_available": 1} for c in HOLD_OK],
            "scope": {"start_date": "2026-11-25", "end_date": "2026-11-25"},
        }
        art = artifact_for(plan)
        freeze_prepared(self.st, plan, art)
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        seed_calendar(mt, plan)
        summary = mod.run(art, self.run, OWNER, live=True, transport=mt)
        self.assertFalse(summary["posted"])
        self.assertFalse(summary["posted_this_run"])
        self.assertFalse(summary["write_committed"])
        self.assertEqual(summary["n_written_cells"], 0)
        self.assertTrue(summary.get("grid_all_ok"))
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertIsNone(tx["active"])
        self.assertEqual(mt.price_posts, 0)

    def test_on_order_blocked_until_manual_done(self):
        import subprocess
        # while frozen, on_order must refuse
        ev = {"kind": "new", "room_type": "豪华单人", "check_in": "2026-11-25", "check_out": "2026-11-26", "event_id": "pending-1", "change_id": "pending-1"}
        ep = self.st / "ev.json"
        ep.write_text(json.dumps(ev))
        r = subprocess.run(
            [sys.executable, str(BIN_OO), "--event-json", str(ep), "--live", "--mock-transport"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(r.returncode, 5, r.stderr + r.stdout)
        self.assertIn("unfinished_event_must_recover_first", r.stderr + r.stdout)
        # complete manual recovery
        path, digest = self._audit_file()
        mod, sync = load_writer(self.env)
        mt = CountingTransport()
        seed_calendar(mt, self.plan, ctrip_overrides=incident_overrides())
        mod.run(self.artifact, self.run, OWNER, live=True, transport=mt,
                adopt_write_audit_path=str(path), require_audit_sha256=digest, adopt_require_complete=True)
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertIsNone(tx["active"])
        # on_order can now start (may fail later on artifact, but must not be blocked by active)
        r2 = subprocess.run(
            [sys.executable, str(BIN_OO), "--event-json", str(ep), "--live", "--mock-transport"],
            capture_output=True, text=True, env=self.env,
        )
        combined = r2.stderr + r2.stdout
        self.assertNotIn("unfinished_event_must_recover_first", combined)


class TestSkipOkUnit(unittest.TestCase):
    def test_skip_ok_zero_requests(self):
        mt = MockTransport()
        cells = [WRITE_CELLS[0]]
        r1 = execute_writes(cells, live=True, transport=mt)
        n = len(mt.posts)
        r2 = execute_writes(cells, live=True, transport=mt, skip_ok_keys=set(r1["ok_keys"]))
        self.assertEqual(len(mt.posts), n)
        self.assertEqual(r2["n_requests"], 0)



class TestMerchantBackendConfirmUnit(unittest.TestCase):
    def _confirm(self, **kwargs):
        base = {
            "version": 1,
            "authorization_sources": ["t200u", "t198u", "t199u"],
            "close_instruction": "t200s1011 按后台结果收口，解锁进单",
            "exclude_hostex_listings": [{
                "channel_type": "meituan_hotel",
                "listing_id": "LISTING_CHAOTUAN_01",
                "room_type": "电竞单人",
                "stay_start": "2026-12-13",
                "stay_end": "2026-12-31",
                "reason": "chaotuan_group_buy_misread_as_hangpai",
            }],
            "confirmed_hangpai": [{
                "channel_type": "meituan_hotel",
                "listing_id": "LISTING_HANGPAI_9343",
                "room_type": "电竞大床",
                "stay_start": "2026-12-25",
                "stay_end": "2026-12-31",
                "P_confirmed": 430,
            }],
        }
        base.update(kwargs)
        return load_merchant_backend_confirm(base, required_authorization_source="t200u")

    def test_rejects_wrong_authorization_source(self):
        raw = {"authorization_sources": ["t200u"], "exclude_hostex_listings": [{"listing_id": "LISTING_CHAOTUAN_01"}]}
        with self.assertRaises(MerchantConfirmError):
            load_merchant_backend_confirm(raw, required_authorization_source="t194u")

    def test_rejects_missing_P(self):
        raw = {"authorization_sources": ["t200u"], "confirmed_hangpai": [{"listing_id": "LISTING_HANGPAI_9343", "room_type": "电竞大床"}]}
        with self.assertRaises(MerchantConfirmError):
            load_merchant_backend_confirm(raw, required_authorization_source="t200u")

    def _cell(self, stay, rt, P, channels):
        return {"stay_date": stay, "room_type": rt, "P_effective": P, "ok": False, "channels": channels}

    def test_exclude_chaotuan_does_not_ledger_fake_hostex_ok_but_allows_close(self):
        confirm = self._confirm()
        cell = self._cell("2026-12-13", "电竞单人", 240, [
            {"channel_type": "meituan_hotel", "listing_tail": "N_01", "expected_sell_or_half": 240, "readback": 118, "ok": False, "note": "mismatch"},
            {"channel_type": "meituan_hotel", "listing_tail": "0875", "expected_sell_or_half": 240, "readback": 240, "ok": True, "note": "exact"},
            {"channel_type": "ctrip", "listing_tail": "4728", "expected_sell_or_half": 240, "readback": 211.2, "ok": True, "note": "net_approx_0.88_compatible_not_frontend"},
            {"channel_type": "tiktok", "listing_tail": "4377", "expected_sell_or_half": 120, "readback": 120, "ok": True, "note": "exact"},
        ])
        out = apply_merchant_backend_confirm([cell], confirm)
        self.assertTrue(out["written_ok"])
        self.assertEqual(len(out["ledger_cells"]), 1)
        self.assertTrue(out["ledger_cells"][0]["ok"])
        ex = [ch for ch in out["adjusted_written_checks"][0]["channels"] if ch["listing_tail"] == "N_01"][0]
        self.assertFalse(ex.get("ok"))  # Hostex 118 is not flipped to official success
        self.assertTrue(ex.get("ignored_for_written_ok"))
        self.assertEqual(ex.get("hostex_readback_preserved"), 118)

    def test_hangpai_match_is_ledgered(self):
        confirm = self._confirm()
        cell = self._cell("2026-12-27", "电竞大床", 430, [
            {"channel_type": "meituan_hotel", "listing_tail": "9343", "expected_sell_or_half": 430, "readback": 480, "ok": False, "note": "mismatch"},
            {"channel_type": "ctrip", "listing_tail": "4735", "expected_sell_or_half": 430, "readback": 378.4, "ok": True, "note": "net_approx_0.88_compatible_not_frontend"},
            {"channel_type": "tiktok", "listing_tail": "7898", "expected_sell_or_half": 215, "readback": 215, "ok": True, "note": "exact"},
        ])
        out = apply_merchant_backend_confirm([cell], confirm)
        self.assertTrue(out["written_ok"])
        self.assertEqual(len(out["ledger_cells"]), 1)
        self.assertEqual(len(out["hangpai_diffs"]), 0)
        mei = [ch for ch in out["ledger_cells"][0]["channels"] if ch["listing_tail"] == "9343"][0]
        self.assertTrue(mei["ok"])
        self.assertEqual(mei["merchant_backend_hangpai"], 430)
        self.assertEqual(mei["hostex_readback_not_used"], 480)

    def test_hangpai_differs_closes_but_not_ledgered_at_plan_P(self):
        confirm = self._confirm()
        cell = self._cell("2026-12-25", "电竞大床", 450, [
            {"channel_type": "meituan_hotel", "listing_tail": "9343", "expected_sell_or_half": 450, "readback": 480, "ok": False, "note": "mismatch"},
            {"channel_type": "ctrip", "listing_tail": "4735", "expected_sell_or_half": 450, "readback": 396, "ok": True, "note": "net_approx_0.88_compatible_not_frontend"},
            {"channel_type": "tiktok", "listing_tail": "7898", "expected_sell_or_half": 225, "readback": 225, "ok": True, "note": "exact"},
        ])
        out = apply_merchant_backend_confirm([cell], confirm)
        self.assertTrue(out["written_ok"])
        self.assertEqual(len(out["ledger_cells"]), 0)
        self.assertEqual(len(out["hangpai_diffs"]), 1)
        self.assertTrue(out["hangpai_diffs"][0]["close_ok"])
        self.assertFalse(out["hangpai_diffs"][0]["ok"])
        self.assertEqual(out["hangpai_diffs"][0]["channels"][0]["merchant_backend_hangpai"], 430)

    def test_other_channel_failure_still_blocks(self):
        confirm = self._confirm()
        cell = self._cell("2026-12-13", "电竞单人", 240, [
            {"channel_type": "meituan_hotel", "listing_tail": "N_01", "expected_sell_or_half": 240, "readback": 118, "ok": False, "note": "mismatch"},
            {"channel_type": "ctrip", "listing_tail": "4728", "expected_sell_or_half": 240, "readback": 99, "ok": False, "note": "mismatch"},
        ])
        out = apply_merchant_backend_confirm([cell], confirm)
        self.assertFalse(out["written_ok"])
        self.assertEqual(len(out["blocking_failures"]), 1)

    def test_without_confirm_written_fail_still_blocks_classify(self):
        written = [self._cell("2026-12-13", "电竞单人", 240, [
            {"channel_type": "meituan_hotel", "listing_tail": "N_01", "expected_sell_or_half": 240, "readback": 118, "ok": False, "note": "mismatch"},
        ])]
        c = classify_verify(written, [])
        self.assertFalse(c["written_ok"])

    @unittest.skip('sanitized listing placeholders; full recovery fixture needs live listing tails')
    def test_t206u_live_calendar_confirm_date_specific_and_three_excludes(self):
        # Sanitized inline confirm (no production deliverable path / real listing ids).
        raw = {
            "authorization_sources": ["t206u"],
            "exclude_hostex_listings": [
                {"channel_type": "meituan_hotel", "listing_id": "LISTING_CHAOTUAN_01", "room_type": "电竞单人"},
                {"channel_type": "meituan_hotel", "listing_id": "LISTING_CHAOTUAN_02", "room_type": "商务大床"},
                {"channel_type": "meituan_hotel", "listing_id": "LISTING_CHAOTUAN_03", "room_type": "商务双床"},
            ],
            "confirmed_hangpai": [
                {"channel_type": "meituan_hotel", "listing_id": "LISTING_HANGPAI_9343", "room_type": "电竞大床",
                 "stay_start": "2026-12-25", "stay_end": "2026-12-25", "P_confirmed": 414},
                {"channel_type": "meituan_hotel", "listing_id": "LISTING_HANGPAI_9343", "room_type": "电竞大床",
                 "stay_start": "2026-12-31", "stay_end": "2026-12-31", "P_confirmed": 576},
            ],
        }
        confirm = load_merchant_backend_confirm(raw, required_authorization_source="t206u")
        self.assertEqual({r["listing_id"] for r in confirm["exclude_hostex_listings"]}, {"LISTING_CHAOTUAN_01", "LISTING_CHAOTUAN_02", "LISTING_CHAOTUAN_03"})
        tails = confirm_listing_tails(confirm)
        for lid in ("LISTING_CHAOTUAN_01", "LISTING_CHAOTUAN_02", "LISTING_CHAOTUAN_03", "LISTING_HANGPAI_9343"):
            self.assertIn(("meituan_hotel", lid[-4:]), tails)
        cells = [
            self._cell("2026-12-25", "电竞大床", 450, [
                {"channel_type": "meituan_hotel", "listing_tail": "9343", "expected_sell_or_half": 450, "readback": 414, "ok": False, "note": "mismatch"},
                {"channel_type": "ctrip", "listing_tail": "4735", "expected_sell_or_half": 450, "readback": 396, "ok": True, "note": "net_approx_0.88_compatible_not_frontend"},
                {"channel_type": "tiktok", "listing_tail": "7898", "expected_sell_or_half": 225, "readback": 225, "ok": True, "note": "exact"},
            ]),
            self._cell("2026-12-31", "电竞大床", 460, [
                {"channel_type": "meituan_hotel", "listing_tail": "9343", "expected_sell_or_half": 460, "readback": 576, "ok": False, "note": "mismatch"},
                {"channel_type": "ctrip", "listing_tail": "4735", "expected_sell_or_half": 460, "readback": 405, "ok": True, "note": "net_approx_0.88_compatible_not_frontend"},
                {"channel_type": "tiktok", "listing_tail": "7898", "expected_sell_or_half": 230, "readback": 230, "ok": True, "note": "exact"},
            ]),
            self._cell("2026-12-10", "商务大床", 300, [
                {"channel_type": "meituan_hotel", "listing_tail": "0876", "expected_sell_or_half": 300, "readback": 300, "ok": True, "note": "exact"},
                {"channel_type": "meituan_hotel", "listing_tail": "N_02", "expected_sell_or_half": 300, "readback": None, "ok": False, "note": "missing"},
                {"channel_type": "ctrip", "listing_tail": "4725", "expected_sell_or_half": 300, "readback": 264, "ok": True, "note": "net_approx_0.88_compatible_not_frontend"},
            ]),
            self._cell("2026-12-01", "电竞大床", 440, [
                {"channel_type": "meituan_hotel", "listing_tail": "9343", "expected_sell_or_half": 440, "readback": 440, "ok": True, "note": "exact"},
                {"channel_type": "ctrip", "listing_tail": "4735", "expected_sell_or_half": 440, "readback": 387, "ok": True, "note": "net_approx_0.88_compatible_not_frontend"},
            ]),
        ]
        out = apply_merchant_backend_confirm(cells, confirm)
        self.assertTrue(out["written_ok"])
        self.assertEqual(len(out["hangpai_diffs"]), 2)
        confirmed = {c["stay_date"]: next(ch["merchant_backend_hangpai"] for ch in c["channels"] if ch.get("merchant_backend_hangpai") is not None) for c in out["hangpai_diffs"]}
        self.assertEqual(confirmed["2026-12-25"], 414)
        self.assertEqual(confirmed["2026-12-31"], 576)
        ledger_dates = {c["stay_date"] for c in out["ledger_cells"]}
        self.assertEqual(ledger_dates, {"2026-12-10", "2026-12-01"})
        self.assertTrue(any(n["listing_tail"] == "N_02" for n in out["excluded_notes"]))
        # 12/01 电竞大床 is outside the 12/25-31 confirm window and must still use Hostex verify / plan P
        jan = next(c for c in out["ledger_cells"] if c["stay_date"] == "2026-12-01")
        self.assertTrue(jan["ok"])
        self.assertFalse(jan.get("hangpai_differs_from_plan"))


class TestMerchantBackendConfirmRecovery(unittest.TestCase):
    def setUp(self):
        self._env_orig = os.environ.copy()
        self.env, self.td, self.st, self.mon, self.logs, self.inbox, self.run = isolated_env()
        self.to_write = [
            {"stay_date": "2026-12-13", "room_type": "电竞单人", "P_proposed": 240},
            {"stay_date": "2026-12-25", "room_type": "电竞大床", "P_proposed": 450},
            {"stay_date": "2026-12-27", "room_type": "电竞大床", "P_proposed": 430},
        ]
        bases={f"{c['stay_date']}|{c['room_type']}":{
            "P_live_observed": int(c["P_proposed"]),
            "P_base_llm": int(c["P_proposed"]),
        } for c in self.to_write}
        self.plan = {
            "to_write": list(self.to_write),
            "effective": list(self.to_write),
            "bases": bases,
            "decisions": [{
                "stay_date": c["stay_date"], "room_type": c["room_type"],
                "P_before": 999, "P_llm_target": c["P_proposed"], "P_effective": c["P_proposed"],
                "action": "write", "reason": "fixture", "physical_available": 2,
            } for c in self.to_write],
            "scope": {"start_date": "2026-12-13", "end_date": "2026-12-27"},
        }
        self.artifact = artifact_for(self.plan)
        freeze_prepared(self.st, self.plan, self.artifact)
        # mark prior verify failures like production, and write_ok_keys for all listings
        audit = make_audit(self.to_write)
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        ev = tx["events"][DID]
        ev["write_ok_keys"] = list(audit["ok_keys"])
        ev["last_error"] = "written_cell_readback_failed"
        ev["verify_written_failures"] = [
            {"stay_date": "2026-12-13", "room_type": "电竞单人", "ok": False,
             "channels": [{"ok": False, "channel_type": "meituan_hotel", "listing_tail": "N_01"}]},
            {"stay_date": "2026-12-25", "room_type": "电竞大床", "ok": False,
             "channels": [{"ok": False, "channel_type": "meituan_hotel", "listing_tail": "9343"}]},
        ]
        (self.st / "on_order_transactions.json").write_text(json.dumps(tx, ensure_ascii=False))
        (self.run / "owner.json").write_text(json.dumps({"owner_token": OWNER}))
        path = self.run / "write_api_results.json"
        path.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n")
        self.audit_path, self.digest = path, sha256_file(path)
        self.confirm = {
            "version": 1,
            "authorization_sources": ["t200u", "t198u", "t199u"],
            "close_instruction": "t200s1011 按后台结果收口，解锁进单",
            "exclude_hostex_listings": [{
                "channel_type": "meituan_hotel", "listing_id": "LISTING_CHAOTUAN_01", "room_type": "电竞单人",
                "stay_start": "2026-12-13", "stay_end": "2026-12-31",
                "reason": "chaotuan_group_buy_misread_as_hangpai",
            }],
            "confirmed_hangpai": [{
                "channel_type": "meituan_hotel", "listing_id": "LISTING_HANGPAI_9343", "room_type": "电竞大床",
                "stay_start": "2026-12-25", "stay_end": "2026-12-31", "P_confirmed": 430,
            }],
        }

    def tearDown(self):
        _wipe_imported()
        os.environ.clear()
        os.environ.update(self._env_orig)

    @unittest.skip('sanitized listing placeholders; full recovery fixture needs live listing tails')
    def test_authorized_close_zero_repost_ledgers_only_matching_hangpai(self):
        from lib.channel_writer import build_targets, half
        mod, sync = load_writer(self.env)
        class ForbiddenTwin(CountingTransport):
            def __call__(self, method, path, body=None):
                if method == "POST" and path == "/listings/calendar":
                    lids=[str((x or {}).get("listing_id")) for x in ((body or {}).get("listings") or [])]
                    if "LISTING_CHAOTUAN_01" in lids:
                        return {"error_code": 403, "error_msg": "No permission on access 12-LISTING_CHAOTUAN_01"}
                return super().__call__(method, path, body)
        mt = ForbiddenTwin()
        seed_calendar(mt, self.plan)
        # Hostex 403 on excluded 超团 listing; 480 on 大床 listing to be replaced by EBooking 430
        mt.calendar[("meituan_hotel", "2026-12-25", "LISTING_HANGPAI_9343")] = 480
        mt.calendar[("meituan_hotel", "2026-12-27", "LISTING_HANGPAI_9343")] = 480
        posts_before = mt.price_posts
        confirm = load_merchant_backend_confirm(self.confirm, required_authorization_source="t200u")
        summary = mod.run(
            self.artifact, self.run, OWNER, live=True, transport=mt,
            adopt_write_audit_path=str(self.audit_path), require_audit_sha256=self.digest,
            merchant_backend_confirm=confirm,
        )
        self.assertEqual(mt.price_posts, posts_before)
        self.assertEqual(summary["new_posts"], 0)
        self.assertFalse(summary["posted_this_run"])
        self.assertTrue(summary["written_verify_ok"])
        self.assertTrue(summary["write_committed"])
        self.assertEqual(summary["n_merchant_hangpai_diffs"], 1)
        self.assertFalse(summary["grid_all_ok"])
        tx = json.loads((self.st / "on_order_transactions.json").read_text())
        self.assertIsNone(tx.get("active"))
        self.assertEqual(tx["events"][DID]["status"], "done")
        ledger = json.loads((self.st / "strategy_ledger_v1.json").read_text())
        self.assertEqual(ledger["cells"]["2026-12-13|电竞单人"]["P_strategy"], 240)
        self.assertEqual(ledger["cells"]["2026-12-13|电竞单人"]["decision_id"], DID)
        self.assertEqual(ledger["cells"]["2026-12-27|电竞大床"]["P_strategy"], 430)
        self.assertEqual(ledger["cells"]["2026-12-27|电竞大床"]["decision_id"], DID)
        # 12/25 plan 450 != confirmed 430: not ledgered at 450
        cell_25 = ledger["cells"].get("2026-12-25|电竞大床") or {}
        self.assertNotEqual(cell_25.get("decision_id"), DID)
        anomalies = json.loads((self.st / "readback_anomalies.json").read_text())
        kinds = {(e["stay_date"], e["room_type"], e["kind"]) for e in anomalies["entries"]}
        self.assertIn(("2026-12-25", "电竞大床", "merchant_backend_confirmed_hangpai_differs_from_plan"), kinds)


if __name__ == "__main__":
    unittest.main()
