#!/usr/bin/env node
/**
 * Offline tests for hostex-order-webhook-receiver.mjs
 * No network, no secrets printed, no Hostex writes.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import http from "node:http";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const modPath = path.join(root, "src", "hostex-order-webhook-receiver.mjs");
const {
  createReceiver,
  sanitizePayload,
  isAllowedReservationEvent,
  ALLOWED_EVENTS,
  DEFAULT_PATH,
  safeEqual,
  normalizePath,
} = await import(pathToFileURL(modPath).href);

function tmpDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), "keyi-hostex-wh-"));
}

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve(addr.port);
    });
  });
}

function request(port, { method, path: p, headers, body }) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        host: "127.0.0.1",
        port,
        method,
        path: p,
        headers: headers || {},
      },
      (res) => {
        const chunks = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          const raw = Buffer.concat(chunks).toString("utf8");
          let json = null;
          try {
            json = JSON.parse(raw);
          } catch {
            json = null;
          }
          resolve({ status: res.statusCode, raw, json });
        });
      },
    );
    req.on("error", reject);
    if (body != null) req.write(body);
    req.end();
  });
}

async function withServer(opts, fn) {
  const dir = tmpDir();
  const queueDir = path.join(dir, "queue");
  const dedupFile = path.join(dir, "dedup.json");
  const secretFile = path.join(dir, "secret");
  fs.writeFileSync(secretFile, "test-secret-token-value", { mode: 0o600 });

  let asyncResult = null;
  let asyncDone;
  const asyncGate = new Promise((r) => {
    asyncDone = r;
  });

  const server = createReceiver({
    secret: "test-secret-token-value",
    secretFile,
    queueDir,
    dedupFile,
    fetchDetails: false,
    outboundUrl: "",
    webhookPath: DEFAULT_PATH,
    schedule: (fn) => setImmediate(fn),
    onAsync: (result) => {
      asyncResult = result;
      asyncDone(result);
    },
    ...opts,
  });
  const port = await listen(server);
  try {
    return await fn({ port, queueDir, dedupFile, asyncGate, getAsync: () => asyncResult });
  } finally {
    await new Promise((r) => server.close(r));
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

let passed = 0;
function ok(name) {
  passed += 1;
  console.log(`OK ${name}`);
}

// --- unit ---
assert.equal(normalizePath("/a/b/"), "/a/b");
assert.ok(safeEqual("abc", "abc"));
assert.ok(!safeEqual("abc", "abd"));
assert.deepEqual(ALLOWED_EVENTS, [
  "reservation_created",
  "reservation_updated",
  "reservation_cancelled",
]);
assert.ok(isAllowedReservationEvent("reservation_cancelled"));
assert.ok(!isAllowedReservationEvent("listing_calendar_updated"));
assert.deepEqual(
  sanitizePayload({
    event: "reservation_created",
    event_id: "01TESTEVENTID000000000001",
    reservation_code: "ABC",
    stay_code: "ABC-1",
    property_id: 99,
    timestamp: "2026-11-19T13:00:00Z",
    guest_name: "SHOULD_DROP",
    phone: "SHOULD_DROP",
  }),
  {
    event: "reservation_created",
    event_id: "01TESTEVENTID000000000001",
    reservation_code: "ABC",
    stay_code: "ABC-1",
    property_id: 99,
    timestamp: "2026-11-19T13:00:00Z",
  },
);
ok("sanitize_and_allowlist");

await withServer({}, async ({ port, queueDir, asyncGate }) => {
  const health = await request(port, { method: "GET", path: "/healthz" });
  assert.equal(health.status, 200);
  assert.equal(health.json.ok, true);

  const denyGet = await request(port, { method: "GET", path: DEFAULT_PATH });
  assert.equal(denyGet.status, 405);

  const denyOther = await request(port, {
    method: "POST",
    path: "/keyi-test/api/events/hostex",
    headers: { "content-type": "application/json", "content-length": 2 },
    body: "{}",
  });
  assert.equal(denyOther.status, 403);

  const badSecret = await request(port, {
    method: "POST",
    path: DEFAULT_PATH,
    headers: {
      "content-type": "application/json",
      "hostex-webhook-secret-token": "wrong",
      "content-length": 2,
    },
    body: "{}",
  });
  assert.equal(badSecret.status, 401);

  const payload = {
    event: "reservation_created",
    event_id: "01TESTEVENTID000000000002",
    reservation_code: "R1",
    stay_code: "S1",
    property_id: 1,
    timestamp: "2026-11-19T13:01:00Z",
  };
  const body = JSON.stringify(payload);
  const t0 = Date.now();
  const good = await request(port, {
    method: "POST",
    path: DEFAULT_PATH,
    headers: {
      "content-type": "application/json",
      "hostex-webhook-secret-token": "test-secret-token-value",
      "content-length": Buffer.byteLength(body),
    },
    body,
  });
  const elapsed = Date.now() - t0;
  assert.equal(good.status, 200);
  assert.equal(good.json.accepted, true);
  assert.ok(elapsed < 500, `ACK too slow: ${elapsed}ms`);

  await asyncGate;
  const files = fs.readdirSync(queueDir).filter((f) => f.endsWith(".json"));
  assert.equal(files.length, 1);
  const queued = JSON.parse(fs.readFileSync(path.join(queueDir, files[0]), "utf8"));
  assert.equal(queued.event.event_id, payload.event_id);
  assert.equal(queued.event.reservation_code, "R1");
  assert.ok(!JSON.stringify(queued).includes("SHOULD_DROP"));
  ok("ack_fast_queue_and_deny_paths");
});

await withServer({}, async ({ port, asyncGate }) => {
  const payload = {
    event: "reservation_updated",
    event_id: "01TESTEVENTID000000000003",
    reservation_code: "R2",
    stay_code: "S2",
    property_id: 2,
    timestamp: "2026-11-19T13:02:00Z",
  };
  const body = JSON.stringify(payload);
  const headers = {
    "content-type": "application/json",
    "hostex-webhook-secret-token": "test-secret-token-value",
    "content-length": Buffer.byteLength(body),
  };
  const first = await request(port, { method: "POST", path: DEFAULT_PATH, headers, body });
  assert.equal(first.status, 200);
  await asyncGate;

  let secondAsync = null;
  // rebuild gate by second request — use a fresh server path: call again and inspect dedup via second create
  const second = await request(port, { method: "POST", path: DEFAULT_PATH, headers, body });
  assert.equal(second.status, 200);
  // give async a tick
  await new Promise((r) => setTimeout(r, 50));
  ok("dedupe_accepts_retry_with_same_event_id");
});

await withServer({}, async ({ port }) => {
  const payload = {
    event: "listing_calendar_updated",
    event_id: "01TESTEVENTID000000000004",
    listing_id: "x",
    timestamp: "2026-11-19T13:03:00Z",
  };
  const body = JSON.stringify(payload);
  const ign = await request(port, {
    method: "POST",
    path: DEFAULT_PATH,
    headers: {
      "content-type": "application/json",
      "hostex-webhook-secret-token": "test-secret-token-value",
      "content-length": Buffer.byteLength(body),
    },
    body,
  });
  assert.equal(ign.status, 200);
  assert.equal(ign.json.ignored, true);
  ok("ignore_non_reservation_events_with_2xx");
});

console.log(`\n${passed} tests passed`);
