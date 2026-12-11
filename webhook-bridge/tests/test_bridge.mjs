#!/usr/bin/env node
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { spawnSync } from "node:child_process";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const mod = await import(
  pathToFileURL(path.join(root, "src/queue-to-platform-worker.mjs")).href
);

let n = 0;
function ok(name) {
  n += 1;
  console.log(`OK ${name}`);
}

const body = mod.buildWakeBody({
  received_at: "2026-11-19T15:00:00Z",
  event: {
    event: "reservation_created",
    event_id: "01TESTBRIDGE000000000001",
    reservation_code: "R",
    stay_code: "S",
    property_id: 1,
    timestamp: "2026-11-19T15:00:00Z",
  },
  details: { reservation_count: 1, stays: [{ status: "accepted" }] },
});
assert.equal(body.schema, mod.SCHEMA);
assert.equal(body.dry_run_only, false);
assert.equal(body.event.event_id, "01TESTBRIDGE000000000001");
assert.ok(!JSON.stringify(body).includes("guest"));
ok("build_wake_body_minimal");

const synth = mod.buildWakeBody({
  synthetic: true,
  dry_run_only: true,
  event: {
    event: "reservation_created",
    event_id: "SYNTH001",
    reservation_code: "SYNTHETIC",
    stay_code: "SYNTHETIC",
    property_id: 0,
    timestamp: "2026-11-19T15:00:00Z",
  },
});
assert.equal(synth.synthetic, true);
assert.equal(synth.dry_run_only, true);
ok("synthetic_forces_dry_run_only");

assert.deepEqual(mod.platformAuthHeader("abc"), { Authorization: "Bearer abc" });
ok("bearer_header_shape");

const dir = fs.mkdtempSync(path.join(os.tmpdir(), "keyi-bridge-"));
const queueDir = path.join(dir, "queue");
const doneDir = path.join(dir, "done");
const failDir = path.join(dir, "fail");
const dedupFile = path.join(dir, "dedup.json");
fs.mkdirSync(queueDir, { recursive: true });

const qfile = path.join(queueDir, "1_01TESTBRIDGE000000000002.json");
fs.writeFileSync(
  qfile,
  JSON.stringify({
    schema: "keyi.hostex.order_webhook.v1",
    received_at: "2026-11-19T15:01:00Z",
    event: {
      event: "reservation_updated",
      event_id: "01TESTBRIDGE000000000002",
      reservation_code: "R2",
      stay_code: "S2",
      property_id: 2,
      timestamp: "2026-11-19T15:01:00Z",
    },
  }),
);

const posts = [];
const runtime = mod.createRuntime({
  queueDir,
  doneDir,
  failDir,
  dedupFile,
  dryHttp: false,
  url: "https://example.invalid/wake",
  token: "test-sender-key",
  fetchImpl: async (url, init) => {
    posts.push({ url, init });
    return {
      status: 200,
      text: async () => "ok",
    };
  },
});
const results = await mod.drainOnce(runtime);
assert.equal(results.length, 1);
assert.equal(results[0].ok, true);
assert.equal(posts.length, 1);
assert.equal(posts[0].init.headers.Authorization, "Bearer test-sender-key");
const posted = JSON.parse(posts[0].init.body);
assert.equal(posted.event.event_id, "01TESTBRIDGE000000000002");
assert.ok(!fs.existsSync(qfile));
assert.equal(fs.readdirSync(doneDir).length, 1);
ok("drain_posts_bearer_and_moves_done");

// dedupe second identical file
const qfile2 = path.join(queueDir, "2_01TESTBRIDGE000000000002.json");
fs.writeFileSync(
  qfile2,
  JSON.stringify({
    event: {
      event: "reservation_updated",
      event_id: "01TESTBRIDGE000000000002",
      reservation_code: "R2",
      stay_code: "S2",
      property_id: 2,
      timestamp: "2026-11-19T15:01:00Z",
    },
  }),
);
const results2 = await mod.drainOnce(runtime);
assert.equal(results2[0].duplicate, true);
assert.equal(posts.length, 1); // no second POST
ok("dedupe_skips_second_post");

// dry http path
const qfile3 = path.join(queueDir, "3_SYNTH.json");
fs.writeFileSync(
  qfile3,
  JSON.stringify({
    synthetic: true,
    dry_run_only: true,
    event: {
      event: "reservation_created",
      event_id: "SYNTHDRY001",
      reservation_code: "SYNTHETIC",
      stay_code: "SYNTHETIC",
      property_id: 0,
      timestamp: "2026-11-19T15:02:00Z",
    },
  }),
);
const dryRt = mod.createRuntime({
  queueDir,
  doneDir,
  failDir,
  dedupFile: path.join(dir, "dedup2.json"),
  dryHttp: true,
});
const dryRes = await mod.drainOnce(dryRt);
assert.equal(dryRes[0].dry, true);
assert.equal(dryRes[0].body.dry_run_only, true);
ok("dry_http_no_network");

// bot adapter
const wakePath = path.join(dir, "wake.json");
const evPath = path.join(dir, "event.json");
fs.writeFileSync(wakePath, JSON.stringify(synth));
const py = spawnSync(
  "python3",
  [path.join(root, "bot/webhook_wake_adapter.py"), "--wake-json", wakePath, "--out-event", evPath],
  { encoding: "utf8" },
);
assert.equal(py.status, 0, py.stderr);
const adapted = JSON.parse(fs.readFileSync(evPath, "utf8"));
assert.equal(adapted.dry_run_only, true);
assert.equal(adapted.kind, "new");
assert.equal(adapted.write_prices, false);
ok("bot_adapter_synthetic_blocks_write");

fs.rmSync(dir, { recursive: true, force: true });
console.log(`\n${n} tests passed`);
