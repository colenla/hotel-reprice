#!/usr/bin/env node
/**
 * Write ONE synthetic queue artifact for safe end-to-end wake tests.
 * Marks synthetic=true and dry_run_only=true so the bot MUST NOT write prices.
 * Does not call Hostex. Does not call the platform (worker does that).
 */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

const QUEUE_DIR =
  process.env.ORDER_EVENT_QUEUE_DIR || "/var/lib/keyi-hostex-order-webhook/queue";
const event =
  process.env.SYNTHETIC_EVENT || "reservation_created";
const event_id =
  process.env.SYNTHETIC_EVENT_ID ||
  `SYNTH${crypto.randomBytes(10).toString("hex").toUpperCase()}`;

fs.mkdirSync(QUEUE_DIR, { recursive: true, mode: 0o750 });
const artifact = {
  schema: "keyi.hostex.order_webhook.v1",
  received_at: new Date().toISOString(),
  synthetic: true,
  dry_run_only: true,
  event: {
    event,
    event_id,
    reservation_code: "SYNTHETIC",
    stay_code: "SYNTHETIC",
    property_id: 0,
    timestamp: new Date().toISOString(),
  },
  details: { skipped: true, reason: "synthetic_no_hostex_fetch" },
  note: "SYNTHETIC — bot must dry-run only; never write prices.",
};
const file = path.join(QUEUE_DIR, `${Date.now()}_${event_id}.json`);
fs.writeFileSync(file, JSON.stringify(artifact, null, 2), { mode: 0o640 });
console.log(JSON.stringify({ ok: true, queued: file, event_id, dry_run_only: true }));
