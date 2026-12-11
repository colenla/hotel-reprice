#!/usr/bin/env python3
from __future__ import annotations

# Optional jsonschema + external contract trees are skipped in the sanitized package.
try:
    from jsonschema import Draft202012Validator  # noqa: F401
    _HAS_JSONSCHEMA = True
except ImportError:  # pragma: no cover
    Draft202012Validator = None  # type: ignore
    _HAS_JSONSCHEMA = False

def _contracts_available(root: str | Path) -> bool:
    from pathlib import Path as _P
    return _P(root).is_dir()

import json
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from lib.channel_writer import MockTransport, build_targets, half
from lib.weidian_export import ROOM_TYPES, build_rows_from_ledger, content_sha256
from lib.weidian_reverify import (
    build_evidence_pack,
    canonical_bytes,
    build_reverify_request,
    clear_reverify_pending_if_safe,
    evidence_sha256,
    evaluate_reverify_ack,
    final_price_payload_hash,
    load_inbox_identity_sources,
    publish_reverify,
    resolve_vps_bind,
    run_official_reverify,
    scope_dates,
    sha256_obj,
    valid_until_from_verified_at,
)

SH = timezone(timedelta(hours=8))


def _ledger(tmp: Path, version=8, prices=None, updated="2026-11-20 21:27:07 Asia/Shanghai"):
    cells = {}
    # default P=200 all rooms 11/20-30
    d0 = date(2026, 11, 20)
    for i in range(11):
        ds = (d0 + timedelta(days=i)).isoformat()
        for _rid, name in ROOM_TYPES:
            P = 200
            if prices and (ds, name) in prices:
                P = prices[(ds, name)]
            cells[f"{ds}|{name}"] = {
                "stay_date": ds, "room_type": name, "P_strategy": P,
                "P_monthly_or_temp_base": P, "source": "test", "decision_id": None,
                "updated_at": updated,
            }
    data = {"version": version, "updated_at": updated, "write_window": [None, None], "cells": cells, "history": []}
    path = tmp / "strategy_ledger_v1.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, data


def _inbox(tmp: Path, ledger_path: Path, *, source_gen="2026-11-20T22:56:41+08:00",
           vps_gen="2026-11-20T22:55:40+08:00", include_jsonl=True, include_vps_gen_in_jsonl=True,
           vps_batch="fp_testbatch"):
    inbox = tmp / "inbox"
    cur = inbox / "current"
    cur.mkdir(parents=True)
    (inbox / "delivery" / "acks").mkdir(parents=True)
    (inbox / "outbox" / "acks").mkdir(parents=True)
    ledger = json.loads(ledger_path.read_text())
    rows = build_rows_from_ledger(ledger, date_lo="2026-11-20", date_hi="2026-11-30")
    csha = content_sha256(rows)
    lsha = __import__("hashlib").sha256(ledger_path.read_bytes()).hexdigest()
    room_payload = []
    for rid, _n in ROOM_TYPES:
        nights = [{"date": r["stay_date"], "priceFen": r["priceFen"]} for r in rows if r["roomTypeId"] == rid]
        room_payload.append({"roomTypeId": rid, "nights": nights})
    wire = {
        "contract": "keyi.weidian-final-price.v1",
        "idempotencyKey": "src-key",
        "generatedAt": source_gen,
        "staleAfter": "2026-11-20T23:56:41+08:00",
        "currency": "CNY",
        "roomTypes": room_payload,
    }
    (cur / "weidian_final_price_batch.json").write_text(json.dumps(wire, indent=2) + "\n")
    payload_sha = __import__("hashlib").sha256((cur / "weidian_final_price_batch.json").read_bytes()).hexdigest()
    man = {
        "batchId": "strategy-v8-test",
        "dateRange": ["2026-11-20", "2026-11-30"],
        "nCells": 88,
        "roomTypeIds": [i for i, _ in ROOM_TYPES],
        "sourceLedgerVersion": ledger["version"],
        "sourceLedgerSha256": lsha,
        "contentSha256": csha,
    }
    (cur / "MANIFEST.json").write_text(json.dumps(man, indent=2) + "\n")
    rec = {
        "ackSchema": "keyi.weidian-pricing-delivery-ack.v1",
        "status": "already_applied",
        "sourceBatchId": "strategy-v8-test",
        "contentSha256": csha,
        "sourceLedgerSha256": lsha,
        "sourceLedgerVersion": ledger["version"],
        "sourceGeneratedAt": source_gen,
        "vpsBatchId": vps_batch,
        "payloadSha256": payload_sha,
        "readbackMatched": True,
        "normalizedPayloadHash": final_price_payload_hash(wire),
    }
    if include_vps_gen_in_jsonl:
        rec["vpsGeneratedAt"] = vps_gen
        rec["vpsStaleAfter"] = "2026-11-20T23:55:40+08:00"
        rec["vpsIdempotencyKey"] = "vps-key"
        ident = {
            "vpsBatchId": vps_batch,
            "vpsGeneratedAt": vps_gen,
            "sourceGeneratedAt": source_gen,
            "contentSha256": csha,
            "normalizedPayloadHash": rec["normalizedPayloadHash"],
            "sourceLedgerVersion": ledger["version"],
            "sourceLedgerSha256": lsha,
            "dbIdempotencyKey": "vps-key",
            "rowCount": 88,
            "ackReadbackMatched": True,
            "sourceClaimProvesApplication": False,
            "synthetic": True,
        }
        ident_dir = inbox / "identity"
        ident_dir.mkdir(parents=True, exist_ok=True)
        (ident_dir / f"{vps_batch}.json").write_text(json.dumps(ident, indent=2) + "\n")
    if include_jsonl:
        (inbox / "delivery" / "acks.jsonl").write_text(json.dumps(rec) + "\n")
    # later file ACK without vpsGeneratedAt
    slim = {k: rec[k] for k in rec if k not in {"vpsGeneratedAt", "vpsStaleAfter", "vpsIdempotencyKey", "sourceGeneratedAt"}}
    (inbox / "outbox" / "acks" / "strategy-v8-test.json").write_text(json.dumps(slim))
    return inbox, csha, lsha


def _fill_calendar(tr: MockTransport, ledger: dict, date_lo="2026-11-21", date_hi="2026-11-30"):
    targets = build_targets()
    d0 = date.fromisoformat(date_lo)
    d1 = date.fromisoformat(date_hi)
    d = d0
    while d <= d1:
        ds = d.isoformat()
        for _rid, name in ROOM_TYPES:
            P = int(ledger["cells"][f"{ds}|{name}"]["P_strategy"])
            for ch, lid, mode in targets[name]:
                price = P if mode == "full" else half(P)
                if ch == "ctrip":
                    price = round(P * 0.88, 1)  # net band
                tr.calendar[(ch, ds, str(lid))] = float(price)
        d += timedelta(days=1)


class TestScopeAndTtl(unittest.TestCase):
    def test_date_rolling_excludes_yesterday(self):
        s = scope_dates(today=date(2026, 11, 21), date_hi="2026-11-30")
        self.assertEqual(s["dateLo"], "2026-11-21")
        self.assertEqual(s["nCells"], 80)
        self.assertEqual(s["historicalExcludedDates"], ["2026-11-20"])
        s2 = scope_dates(today=date(2026, 11, 22), date_hi="2026-11-30")
        self.assertEqual(s2["dateLo"], "2026-11-22")
        self.assertEqual(s2["nCells"], 72)
        self.assertEqual(s2["historicalExcludedDates"], ["2026-11-20", "2026-11-21"])

    def test_today_after_window_empty(self):
        s = scope_dates(today=date(2026, 12, 1), date_hi="2026-11-30")
        self.assertTrue(s["empty"])
        self.assertEqual(s["nCells"], 0)

    def test_valid_until_from_verified_at_not_now(self):
        va = datetime(2026, 11, 21, 8, 29, 45, tzinfo=SH)
        now = datetime(2026, 11, 21, 10, 0, 0, tzinfo=SH)
        vu = valid_until_from_verified_at(va, cap_minutes=60)
        self.assertEqual(vu.isoformat(), "2026-11-21T09:29:45+08:00")
        self.assertLess(vu, now)


class TestBind(unittest.TestCase):
    def test_split_generated_at_from_jsonl(self):
        td = Path(tempfile.mkdtemp())
        lp, _ = _ledger(td)
        inbox, csha, lsha = _inbox(td, lp)
        r = resolve_vps_bind(inbox, compat_payload=None)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["bind"]["sourceGeneratedAt"], "2026-11-20T22:56:41+08:00")
        self.assertEqual(r["bind"]["vpsGeneratedAt"], "2026-11-20T22:55:40+08:00")
        self.assertNotEqual(r["bind"]["sourceGeneratedAt"], r["bind"]["vpsGeneratedAt"])
        self.assertNotIn("generatedAt", r["bind"])

    def test_fail_closed_without_vps_generated_at(self):
        td = Path(tempfile.mkdtemp())
        lp, _ = _ledger(td)
        inbox, *_ = _inbox(td, lp, include_jsonl=True, include_vps_gen_in_jsonl=False)
        r = resolve_vps_bind(inbox, compat_payload=None)
        self.assertFalse(r["ok"])
        self.assertIn("vpsGeneratedAt", r["missingFields"])
        self.assertIsNone(r["bind"]["vpsGeneratedAt"])


class TestOfficialAndPublish(unittest.TestCase):
    def _run(self, today=date(2026, 11, 21), version=8, break_price=False, cap=60,
             now=None, write_ready=False, drop_listing=False):
        td = Path(tempfile.mkdtemp())
        lp, ledger = _ledger(td, version=version)
        inbox, *_ = _inbox(td, lp)
        tr = MockTransport()
        _fill_calendar(tr, ledger)
        if break_price:
            data = json.loads(lp.read_text(encoding="utf-8"))
            data["cells"]["2026-11-21|电竞大床"]["P_strategy"] = 999
            lp.write_text(json.dumps(data), encoding="utf-8")
        if drop_listing:
            # remove one expected key
            keys = [k for k in tr.calendar if k[0] == "tiktok"]
            del tr.calendar[keys[0]]
        now = now or datetime(2026, 11, 21, 8, 29, 45, tzinfo=SH)
        # Freeze "now" used for verifiedAt by passing now=; run uses now_sh for finished unless now provided
        run = run_official_reverify(
            ledger_path=lp, inbox=inbox, transport=tr,
            today=today, now=now, compat_payload=None, cap_minutes=cap,
        )
        pub = publish_reverify(run, inbox=inbox, write_ready=write_ready, now=now)
        return td, inbox, run, pub

    def test_success_80_cells_no_ready_default(self):
        td, inbox, run, pub = self._run(write_ready=False)
        self.assertTrue(run["ok"], run.get("reasons"))
        self.assertEqual(run["scope"]["nCells"], 80)
        self.assertEqual(run["scope"]["historicalExcludedDates"], ["2026-11-20"])
        self.assertEqual(sum(1 for c in run["cellResults"] if c["ok"]), 80)
        # all ctrip net notes, meituan+tiktok exact — at least ctrip uses net
        ctrip_notes = {ch["note"] for c in run["cellResults"] for ch in c["channels"] if ch["channel_type"]=="ctrip"}
        self.assertTrue(any("0.88" in n or "net" in n for n in ctrip_notes))
        self.assertTrue(pub["published"])
        self.assertFalse(pub["writeReady"])
        self.assertFalse((inbox / "reverify" / "incoming" / pub["verificationId"] / "READY").exists())
        self.assertFalse((inbox / "reverify" / "outbox" / "PENDING_REVERIFY").exists())
        req = run["requestWrap"]["request"]
        self.assertEqual(req["bind"]["vpsGeneratedAt"], "2026-11-20T22:55:40+08:00")
        self.assertEqual(req["bind"]["sourceGeneratedAt"], "2026-11-20T22:56:41+08:00")
        self.assertEqual(req["verification"]["validUntil"], "2026-11-21T09:29:45+08:00")
        # evidence hash covers pack
        pack_sha = run["requestWrap"]["evidencePackSha256"]
        self.assertEqual(pack_sha, sha256_obj(run["evidencePack"]))
        body_hash = evidence_sha256(req)
        self.assertEqual(body_hash, run["requestWrap"]["evidenceSha256"])

    def test_mismatch_not_renewable_and_not_published(self):
        # calendar still has P=200 but ledger cell changed to 999 for one room-date
        td, inbox, run, pub = self._run(break_price=True)
        self.assertFalse(run["ok"])
        self.assertIn("cell_mismatch_or_incomplete", run["reasons"])
        self.assertFalse(pub["published"])

    def test_missing_listing_fails(self):
        td, inbox, run, pub = self._run(drop_listing=True)
        self.assertFalse(run["ok"])
        self.assertTrue(any("missing" in r for r in run["reasons"]))
        self.assertFalse(pub["published"])

    def test_stale_evidence_not_renewed(self):
        # verifiedAt 08:29, cap 60, clock 10:00 → validUntil already passed
        now = datetime(2026, 11, 21, 8, 29, 45, tzinfo=SH)
        td = Path(tempfile.mkdtemp())
        lp, ledger = _ledger(td)
        inbox, *_ = _inbox(td, lp)
        tr = MockTransport()
        _fill_calendar(tr, ledger)
        run = run_official_reverify(
            ledger_path=lp, inbox=inbox, transport=tr,
            today=date(2026, 11, 21), now=now, compat_payload=None, cap_minutes=60,
        )
        # Force stale by publishing with a later clock against already-built validUntil
        # rebuild: inject later now into request by re-calling build with later clock
        from lib.weidian_reverify import build_reverify_request
        ident_rec, match_ack, _ = load_inbox_identity_sources(inbox, run["bind"]["bind"])
        wrap = build_reverify_request(
            bind=run["bind"]["bind"], pack=run["evidencePack"],
            verified_at=now, scope=run["scope"], price_changed=False,
            cap_minutes=60, now=datetime(2026, 11, 21, 10, 0, 0, tzinfo=SH),
            matching_ack=match_ack, identity_record=ident_rec,
            landed_payload=json.loads((inbox / "current" / "weidian_final_price_batch.json").read_text()),
        )
        self.assertTrue(wrap["staleVsClock"])
        run2 = {**run, "requestWrap": wrap, "ok": True}
        # evaluate_run would mark not ok; publish must also refuse
        pub = publish_reverify(run2, inbox=inbox, write_ready=True)
        self.assertFalse(pub["published"])
        self.assertEqual(pub["decision"], "refuse_stale_evidence")

    def test_ledger_moved_fails(self):
        td = Path(tempfile.mkdtemp())
        lp, ledger = _ledger(td, version=8)
        inbox, *_ = _inbox(td, lp)
        tr = MockTransport()
        _fill_calendar(tr, ledger)

        class MovingTransport(MockTransport):
            def __call__(self, method, path, body=None):
                # After first calendar call, bump ledger version/hash
                if method == "POST" and path == "/listings/calendar":
                    data = json.loads(lp.read_text())
                    data["version"] = 9
                    data["updated_at"] = "2026-11-21 08:40:00 Asia/Shanghai"
                    lp.write_text(json.dumps(data))
                return super().__call__(method, path, body)

        tr2 = MovingTransport()
        tr2.calendar = tr.calendar
        run = run_official_reverify(
            ledger_path=lp, inbox=inbox, transport=tr2,
            today=date(2026, 11, 21),
            now=datetime(2026, 11, 21, 8, 29, 45, tzinfo=SH),
            compat_payload=None,
        )
        self.assertFalse(run["ok"])
        self.assertTrue(any("ledger" in r for r in run["reasons"]))

    def test_new_ledger_version_same_prices_not_bound_to_old_batch(self):
        td = Path(tempfile.mkdtemp())
        lp, ledger = _ledger(td, version=9)  # new version, same prices
        inbox, *_ = _inbox(td, lp)  # inbox manifest will be v9 if we built from this ledger
        # Simulate stale bind: rewrite inbox manifest/jsonl to still say version 8 / old bind
        # Easier: create inbox from v8 copy then replace ledger file with v9 same cells
        td2 = Path(tempfile.mkdtemp())
        lp8, led8 = _ledger(td2, version=8)
        inbox, *_ = _inbox(td2, lp8)
        # overwrite ledger with v9 same prices
        lp9, led9 = _ledger(td2, version=9)
        self.assertEqual(lp9, lp8)
        tr = MockTransport()
        _fill_calendar(tr, led9)
        run = run_official_reverify(
            ledger_path=lp9, inbox=inbox, transport=tr,
            today=date(2026, 11, 21),
            now=datetime(2026, 11, 21, 8, 29, 45, tzinfo=SH),
            compat_payload=None,
        )
        self.assertFalse(run["ok"])
        self.assertIn("ledger_version_ne_bind_refuse_old_vps_batch", run["reasons"])

    def test_evidence_tamper_changes_hash(self):
        td, inbox, run, pub = self._run()
        pack = json.loads(json.dumps(run["evidencePack"]))
        pack["cells"][0]["weidian_priceFen"] = 1
        self.assertNotEqual(sha256_obj(pack), run["requestWrap"]["evidencePackSha256"])
        # ACK with wrong evidence hash is not success
        ack = {
            "status": "reverified",
            "idempotencyKey": run["requestWrap"]["idempotencyKey"],
            "evidenceSha256": "0" * 64,
            "readbackMatched": True,
            "vpsGeneratedAt": "2026-11-20T22:55:40+08:00",
            "sourceGeneratedAt": "2026-11-20T22:56:41+08:00",
            "contentSha256": run["requestWrap"]["request"]["bind"]["contentSha256"],
            "sourceLedgerSha256": run["requestWrap"]["request"]["bind"]["sourceLedgerSha256"],
            "vpsBatchId": "fp_testbatch",
        }
        ev = evaluate_reverify_ack(
            ack, request=run["requestWrap"]["request"],
            evidence_sha=run["requestWrap"]["evidenceSha256"], pending_id=None,
        )
        self.assertFalse(ev["ok"])
        self.assertIn("evidenceSha256_mismatch", ev["reasons"])

    def test_replay_same_hash_ack_and_race_old_ack(self):
        td, inbox, run, pub = self._run(write_ready=True)
        self.assertTrue(pub["promoted"])
        pending = (inbox / "reverify" / "outbox" / "PENDING_REVERIFY").read_text().strip()
        ack = {
            "status": "reverified",
            "idempotencyKey": pending,
            "evidenceSha256": run["requestWrap"]["evidenceSha256"],
            "readbackMatched": True,
            "vpsGeneratedAt": "2026-11-20T22:55:40+08:00",
            "sourceGeneratedAt": "2026-11-20T22:56:41+08:00",
            "contentSha256": run["requestWrap"]["request"]["bind"]["contentSha256"],
            "sourceLedgerSha256": run["requestWrap"]["request"]["bind"]["sourceLedgerSha256"],
            "vpsBatchId": "fp_testbatch",
        }
        # write ack
        (inbox / "reverify" / "outbox" / "acks").mkdir(parents=True, exist_ok=True)
        (inbox / "reverify" / "outbox" / "acks" / f"{pending}.json").write_text(json.dumps(ack))
        dry = clear_reverify_pending_if_safe(inbox, dry_run=True)
        self.assertEqual(dry["decision"], "would_clear")
        applied = clear_reverify_pending_if_safe(inbox, dry_run=False)
        self.assertTrue(applied["cleared"])
        # replay clear — no pending
        again = clear_reverify_pending_if_safe(inbox, dry_run=False)
        self.assertEqual(again["decision"], "no_pending")
        # race: pending is a NEW id, old ack must not clear
        (inbox / "reverify" / "outbox" / "PENDING_REVERIFY").write_text("reverify-NEW\n")
        ev = evaluate_reverify_ack(
            ack, request=run["requestWrap"]["request"],
            evidence_sha=run["requestWrap"]["evidenceSha256"], pending_id="reverify-NEW",
        )
        self.assertTrue(ev["pendingRaceOldAck"])
        self.assertFalse(ev["wouldClearPending"])
        raced = clear_reverify_pending_if_safe(inbox, dry_run=False)
        self.assertFalse(raced["cleared"])
        self.assertEqual((inbox / "reverify" / "outbox" / "PENDING_REVERIFY").read_text().strip(), "reverify-NEW")

    def test_bool_not_int_readback(self):
        td, inbox, run, pub = self._run()
        ack = {
            "status": "reverified",
            "idempotencyKey": run["requestWrap"]["idempotencyKey"],
            "evidenceSha256": run["requestWrap"]["evidenceSha256"],
            "readbackMatched": 80,  # int count not allowed
            "vpsGeneratedAt": "2026-11-20T22:55:40+08:00",
            "sourceGeneratedAt": "2026-11-20T22:56:41+08:00",
            "contentSha256": run["requestWrap"]["request"]["bind"]["contentSha256"],
            "sourceLedgerSha256": run["requestWrap"]["request"]["bind"]["sourceLedgerSha256"],
            "vpsBatchId": "fp_testbatch",
        }
        ev = evaluate_reverify_ack(
            ack, request=run["requestWrap"]["request"],
            evidence_sha=run["requestWrap"]["evidenceSha256"], pending_id=None,
        )
        self.assertFalse(ev["ok"])
        self.assertIn("readbackMatched_not_bool", ev["reasons"])


if __name__ == "__main__":
    unittest.main()

class TestCtripOfficialCompareFunction(unittest.TestCase):
    """Locks the live compare in lib/channel_writer.py:verify_official_readback.

    Does not change the function. Documents exact P and the 0.88 yuan band
    abs(v - P*0.88) <= max(3.0, P*0.03). This is wider than a strict
    observed_fen == P*88 zero-residual rule.
    """

    def _ctrip(self, P, v, ds="2026-11-22", rt="电竞大床"):
        from lib.channel_writer import verify_official_readback, build_targets, half
        cells = [{"stay_date": ds, "room_type": rt, "P_proposed": P}]
        quotes = []
        for ch, lid, mode in build_targets()[rt]:
            if ch == "ctrip":
                price = v
            else:
                price = half(P) if mode == "half" else P
            quotes.append({"channel_type": ch, "listing_id": str(lid), "stay_date": ds, "price": price})
        row = verify_official_readback(cells, quotes)[0]
        return next(c for c in row["channels"] if c["channel_type"] == "ctrip")

    def test_exact_sell_P_passes_with_note_exact(self):
        r = self._ctrip(430, 430.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["note"], "exact")
        self.assertEqual(r["expected_sell_or_half"], 430)

    def test_exact_088_zero_residual_passes_net_note(self):
        r = self._ctrip(430, 378.4)  # 430*88/100
        self.assertTrue(r["ok"])
        self.assertEqual(r["note"], "net_approx_0.88_compatible_not_frontend")

    def test_band_is_max_3_yuan_or_3_percent_of_P(self):
        # P=430 → band 12.9 yuan around 378.4; 3 yuan would be narrower
        band = max(3.0, 430 * 0.03)
        self.assertEqual(band, 12.9)
        inside = self._ctrip(430, 378.4 + band - 0.01)
        outside = self._ctrip(430, 378.4 + band + 0.01)
        self.assertTrue(inside["ok"])
        self.assertFalse(outside["ok"])
        # P=170 → band 5.1, so +3.0 still ok (not a flat ±0 fen rule)
        self.assertTrue(self._ctrip(170, 149.6 + 3.0)["ok"])
        self.assertTrue(self._ctrip(170, 149.6 + 5.1)["ok"])
        self.assertFalse(self._ctrip(170, 149.6 + 5.2)["ok"])

    def test_nonzero_residual_inside_band_still_ok_on_this_side(self):
        # 378.0 is 0.4 yuan off exact 0.88*430; source accepts; strict P*88 fen would not
        r = self._ctrip(430, 378.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["note"], "net_approx_0.88_compatible_not_frontend")


@unittest.skipUnless(_HAS_JSONSCHEMA and _contracts_available(r'./var/omitted-reverify-contracts'), 'reverify contracts/jsonschema omitted from sanitized package')
class TestCanonicalVectorsAndFrozenSchemaShape(unittest.TestCase):
    def test_canonical_vectors_match_peer(self):
        from lib.weidian_reverify import canonical_bytes, sha256_obj
        vecs = json.loads(Path(
            "./var/omitted-reverify-contracts"
        ).read_text())
        for v in vecs["vectors"]:
            self.assertEqual(canonical_bytes(v["value"]).decode(), v["canonical"], v["name"])
            self.assertEqual(sha256_obj(v["value"]), v["sha256"], v["name"])
        pack = json.loads(Path(
            "./var/omitted-reverify-contracts"
        ).read_text())
        self.assertEqual(sha256_obj(pack), vecs["evidencePackSha256"])

    def test_duplicate_ack_can_clear_matching_pending(self):
        td, inbox, run, pub = TestOfficialAndPublish()._run(write_ready=True)
        pending = (inbox / "reverify" / "outbox" / "PENDING_REVERIFY").read_text().strip()
        ack = {
            "ackSchema": "keyi.weidian-final-price-reverify-ack.v1",
            "status": "duplicate",
            "event": "weidian_pricing_reverify_requested",
            "idempotencyKey": pending,
            "evidenceSha256": run["requestWrap"]["evidenceSha256"],
            "readbackMatched": True,
            "duplicate": True,
            "pendingCleared": False,
            "vpsGeneratedAt": "2026-11-20T22:55:40+08:00",
            "sourceGeneratedAt": "2026-11-20T22:56:41+08:00",
            "contentSha256": run["requestWrap"]["request"]["bind"]["contentSha256"],
            "sourceLedgerSha256": run["requestWrap"]["request"]["bind"]["sourceLedgerSha256"],
            "vpsBatchId": "fp_testbatch",
        }
        ev = evaluate_reverify_ack(
            ack, request=run["requestWrap"]["request"],
            evidence_sha=run["requestWrap"]["evidenceSha256"], pending_id=pending,
        )
        self.assertTrue(ev["ok"], ev)
        self.assertTrue(ev["wouldClearPending"])


@unittest.skipUnless(_HAS_JSONSCHEMA and _contracts_available(r'./var/omitted-reverify-contracts'), 'reverify contracts/jsonschema omitted from sanitized package')
class TestSchemaAlignedFixture29ab23f(unittest.TestCase):
    """Offline alignment to undeployed review-29ab23f. Does not write READY or POST."""

    ROOT = Path("./var/omitted-reverify-contracts")
    FIX = Path("./var/omitted-reverify-contracts")

    def test_example_and_cli_fixture_evidence_and_pack_sha(self):
        ex = json.loads((self.ROOT / "examples" / "reverify.json").read_text())
        self.assertEqual(evidence_sha256(ex), "23299b9f71dcbf12f3ed90cddb7bf7e331eba9089d7448e299bd240706d1d659")
        self.assertEqual(sha256_obj(ex["evidencePack"]), "11e30935a792ba03319e13befbe9f29046158149aa0efc47272f14b5af86c5c5")
        self.assertEqual(ex["verification"]["nHistoricalExcluded"], 8)
        self.assertEqual(ex["verification"]["scope"]["historicalExcludedDates"], ["2026-11-20"])
        fixture = json.loads((self.FIX / "reverify.json").read_text())
        self.assertEqual(canonical_bytes(fixture), canonical_bytes(ex))
        self.assertEqual(evidence_sha256(fixture), evidence_sha256(ex))
        man = json.loads((self.FIX / "MANIFEST.json").read_text())
        peer_man = json.loads((self.ROOT / "examples" / "MANIFEST.json").read_text())
        self.assertEqual(canonical_bytes(man), canonical_bytes(peer_man))
        self.assertFalse((self.FIX / "READY").exists())

    def test_nHistoricalExcluded_counts_cells_not_dates(self):
        scope = scope_dates(today=date(2026, 11, 21), date_hi="2026-11-30")
        self.assertEqual(scope["historicalExcludedDates"], ["2026-11-20"])
        n = len(scope["historicalExcludedDates"]) * len(scope["roomTypeIds"])
        self.assertEqual(n, 8)

    def test_peer_examples_validate_against_machine_schema(self):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            import sys
            sys.path.insert(0, "/tmp/jsv/lib/python3.13/site-packages")
            sys.path.insert(0, "/tmp/jsv/lib/python3.12/site-packages")
            sys.path.insert(0, "/tmp/jsv/lib/python3.11/site-packages")
            from jsonschema import Draft202012Validator
        schema = json.loads((self.ROOT / "reverify.schema.json").read_text())
        docs = {
            "request": json.loads((self.FIX / "reverify.json").read_text()),
            "manifest": json.loads((self.FIX / "MANIFEST.json").read_text()),
            "evidencePack": json.loads((self.FIX / "evidence_pack.canonical.json").read_text()),
        }
        for name, doc in docs.items():
            vschema = {**schema, "allOf": [{"$ref": f"#/$defs/{name}"}]}
            errs = list(Draft202012Validator(vschema).iter_errors(doc))
            self.assertEqual(errs, [], f"{name}: " + "; ".join(e.message for e in errs[:8]))

    def test_frozen_29ab23f_schema_rejects_rolling_scope(self):
        """Historical 29ab23f snapshot schema stays frozen; do not fake dates to pass it."""
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            import sys
            sys.path.insert(0, "/tmp/jsv/lib/python3.13/site-packages")
            sys.path.insert(0, "/tmp/jsv/lib/python3.12/site-packages")
            sys.path.insert(0, "/tmp/jsv/lib/python3.11/site-packages")
            from jsonschema import Draft202012Validator
        schema = json.loads((self.ROOT / "reverify.schema.json").read_text())
        ex = json.loads((self.ROOT / "examples" / "reverify.json").read_text())
        rolled = json.loads(json.dumps(ex))
        rolled["verification"]["scope"]["dateLo"] = "2026-11-22"
        rolled["verification"]["scope"]["historicalExcludedDates"] = ["2026-11-20", "2026-11-21"]
        rolled["verification"]["scope"]["nCells"] = 72
        rolled["verification"]["nCellsVerified"] = 72
        rolled["verification"]["nHistoricalExcluded"] = 16
        vschema = {**schema, "allOf": [{"$ref": "#/$defs/request"}]}
        errs = list(Draft202012Validator(vschema).iter_errors(rolled))
        self.assertTrue(errs, "rolling 11/22 scope must fail this frozen snapshot schema")


@unittest.skipUnless(_HAS_JSONSCHEMA and _contracts_available(r'./var/omitted-reverify-contracts'), 'reverify contracts/jsonschema omitted from sanitized package')
class TestB59debcRollingSchema(unittest.TestCase):
    ROOT = Path("./var/omitted-reverify-contracts")

    def _validator(self):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            import sys
            sys.path.insert(0, "/tmp/jsv/lib/python3.13/site-packages")
            sys.path.insert(0, "/tmp/jsv/lib/python3.12/site-packages")
            sys.path.insert(0, "/tmp/jsv/lib/python3.11/site-packages")
            from jsonschema import Draft202012Validator
        schema = json.loads((self.ROOT / "reverify.schema.json").read_text())
        return Draft202012Validator, schema

    def test_old_example_evidence_sha_unchanged_and_schema_ok(self):
        Draft, schema = self._validator()
        ex = json.loads((self.ROOT / "examples" / "reverify.json").read_text())
        self.assertEqual(evidence_sha256(ex), "23299b9f71dcbf12f3ed90cddb7bf7e331eba9089d7448e299bd240706d1d659")
        errs = list(Draft({**schema, "allOf": [{"$ref": "#/$defs/request"}]}).iter_errors(ex))
        self.assertEqual(errs, [])

    def test_scope_11_22_is_72_verified_16_excluded(self):
        scope = scope_dates(today=date(2026, 11, 22), date_hi="2026-11-30")
        self.assertEqual(scope["dateLo"], "2026-11-22")
        self.assertEqual(scope["nCells"], 72)
        self.assertEqual(scope["historicalExcludedDates"], ["2026-11-20", "2026-11-21"])
        self.assertEqual(len(scope["historicalExcludedDates"]) * len(scope["roomTypeIds"]), 16)

    def test_new_batch_example_schema_ok_but_not_server_complete(self):
        Draft, schema = self._validator()
        ex = json.loads((self.ROOT / "examples" / "new-batch.reverify.json").read_text())
        self.assertEqual(ex["verification"]["nCellsVerified"], 72)
        self.assertEqual(ex["verification"]["nHistoricalExcluded"], 16)
        self.assertEqual(len(ex["evidencePack"]["cells"]), 1)  # shape only; server would reject
        errs = list(Draft({**schema, "allOf": [{"$ref": "#/$defs/request"}]}).iter_errors(ex))
        self.assertEqual(errs, [])

    def test_appliedProof_schema_hole_accepts_non_object(self):
        """Document the unconstrained appliedProof property; do not paper over it."""
        Draft, schema = self._validator()
        ex = json.loads((self.ROOT / "examples" / "reverify.json").read_text())
        ex["appliedProof"] = "not-an-object"
        errs = list(Draft({**schema, "allOf": [{"$ref": "#/$defs/request"}]}).iter_errors(ex))
        self.assertEqual(errs, [], "schema currently allows non-object appliedProof; teammate must add oneOf")

    def test_ctrip_integer_closed_edge_differs_from_live_float_writer(self):
        """Do not change verify_official_readback. Integer closed high edge is 39130 fen."""
        def theirs(P, ofen):
            c = 100 * P
            if ofen == c:
                return "exact"
            return "net_approx_0.88_compatible_not_frontend" if abs(100 * ofen - 88 * c) <= max(30000, 3 * c) else "reject"
        from lib.channel_writer import verify_official_readback, build_targets, half
        def ours_note(P, v, ds="2026-11-22", rt="电竞大床"):
            cells = [{"stay_date": ds, "room_type": rt, "P_proposed": P}]
            quotes = []
            for ch, lid, mode in build_targets()[rt]:
                price = v if ch == "ctrip" else (half(P) if mode == "half" else P)
                quotes.append({"channel_type": ch, "listing_id": str(lid), "stay_date": ds, "price": price})
            row = verify_official_readback(cells, quotes)[0]
            c = next(x for x in row["channels"] if x["channel_type"] == "ctrip")
            return ("net_approx_0.88_compatible_not_frontend" if c["ok"] and c["note"] != "exact" else ("exact" if c["ok"] else "reject"), c["ok"])
        # advertised closed high: integer accepts, live float writer rejects
        self.assertEqual(theirs(430, 39130), "net_approx_0.88_compatible_not_frontend")
        note, ok = ours_note(430, 391.3)
        self.assertFalse(ok)
        self.assertEqual(note, "reject")
        # 1 fen below exact P: integer rejects, live float may accept due to <0.01
        self.assertEqual(theirs(430, 42999), "reject")
        note, ok = ours_note(430, 429.99)
        self.assertTrue(ok)
