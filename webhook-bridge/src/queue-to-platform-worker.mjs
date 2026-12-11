#!/usr/bin/env node
/**
 * Independent worker: Hostex order webhook QUEUE → Grok Bot / Cursor platform
 * webhook-routine wake (async).
 *
 * Why separate from Hostex:
 * - Hostex only sends Hostex-Webhook-Secret-Token and needs 2xx within 5s.
 * - Platform routine webhook expects the panel sender key (typically
 *   Authorization: Bearer <sender-key>). Hostex cannot attach that header.
 * - Receiver already ACKs Hostex and writes sanitized JSON into QUEUE_DIR.
 *   This worker forwards a MINIMAL wake body; it never writes prices.
 *
 * Secrets (VPS files, 0600 — never commit / never chat):
 *   ORDER_WAKE_URL_FILE   default /etc/keyi-platform-order-wake.url
 *   ORDER_WAKE_TOKEN_FILE default /etc/keyi-platform-order-wake.token
 *
 * Do NOT reuse: Hostex webhook secret, Hostex access token,
 * /etc/keyi-pricing-push.token, readonly-proxy auth token.
 */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { pathToFileURL } from "node:url";

export const SCHEMA = "keyi.platform.order_wake.v1";
export const ALLOWED_EVENTS = new Set([
  "reservation_created",
  "reservation_updated",
  "reservation_cancelled",
]);

const QUEUE_DIR =
  process.env.ORDER_EVENT_QUEUE_DIR || "/var/lib/keyi-hostex-order-webhook/queue";
const DONE_DIR =
  process.env.ORDER_EVENT_DONE_DIR || "/var/lib/keyi-hostex-order-webhook/forwarded";
const FAIL_DIR =
  process.env.ORDER_EVENT_FAIL_DIR || "/var/lib/keyi-hostex-order-webhook/forward_failed";
const DEDUP_FILE =
  process.env.ORDER_WAKE_DEDUP_FILE || "/var/lib/keyi-hostex-order-webhook/wake_dedup.json";
const URL_FILE = process.env.ORDER_WAKE_URL_FILE || "/etc/keyi-platform-order-wake.url";
const TOKEN_FILE =
  process.env.ORDER_WAKE_TOKEN_FILE || "/etc/keyi-platform-order-wake.token";
const POLL_MS = Number(process.env.ORDER_WAKE_POLL_MS || 2000);
const DEDUP_MAX = Number(process.env.ORDER_WAKE_DEDUP_MAX || 2000);
const ONCE = String(process.env.ORDER_WAKE_ONCE || "") === "1";
const DRY_HTTP = String(process.env.ORDER_WAKE_DRY_HTTP || "") === "1";

export function readSecretFile(filePath) {
  const raw = fs.readFileSync(filePath, "utf8").trim();
  if (!raw) throw new Error("empty_secret_file");
  return raw;
}

export function ensureDir(dir) {
  fs.mkdirSync(dir, { recursive: true, mode: 0o750 });
}

export function loadDedup(filePath) {
  try {
    if (!fs.existsSync(filePath)) return [];
    const data = JSON.parse(fs.readFileSync(filePath, "utf8"));
    const ids = Array.isArray(data) ? data : data?.event_ids;
    return Array.isArray(ids) ? ids.map(String) : [];
  } catch {
    return [];
  }
}

export function saveDedup(filePath, ids) {
  ensureDir(path.dirname(filePath));
  const trimmed = ids.slice(-DEDUP_MAX);
  const tmp = filePath + ".tmp";
  fs.writeFileSync(
    tmp,
    JSON.stringify({ event_ids: trimmed, updated_at: new Date().toISOString() }, null, 2),
    { mode: 0o640 },
  );
  fs.renameSync(tmp, filePath);
  return trimmed;
}

export function claimWakeId(filePath, eventId) {
  const id = String(eventId || "");
  if (!id) return { duplicate: true, reason: "missing_event_id" };
  const ids = loadDedup(filePath);
  if (ids.includes(id)) return { duplicate: true, reason: "seen" };
  ids.push(id);
  saveDedup(filePath, ids);
  return { duplicate: false };
}

/** Build the body POSTed to the platform routine webhook. */
export function buildWakeBody(queueArtifact, opts = {}) {
  const ev = queueArtifact?.event || {};
  const event_id = String(ev.event_id || "");
  const event = String(ev.event || "");
  const synthetic = Boolean(queueArtifact?.synthetic || opts.synthetic);
  const dry_run_only = Boolean(
    queueArtifact?.dry_run_only || opts.dry_run_only || synthetic,
  );
  if (!event_id) throw new Error("missing_event_id");
  if (!ALLOWED_EVENTS.has(event) && !synthetic) {
    throw new Error("event_not_allowed");
  }
  return {
    schema: SCHEMA,
    source: "keyi-hostex-order-webhook-bridge",
    hint: "wake_on_order",
    synthetic,
    dry_run_only,
    received_at: queueArtifact?.received_at || null,
    forwarded_at: new Date().toISOString(),
    event: {
      event: event || "reservation_created",
      event_id,
      reservation_code: ev.reservation_code ?? null,
      stay_code: ev.stay_code ?? null,
      property_id: ev.property_id ?? null,
      timestamp: ev.timestamp ?? null,
      ...(ev.sub_event ? { sub_event: String(ev.sub_event) } : {}),
    },
    // Coarse only — never guest name/phone
    details_summary: queueArtifact?.details
      ? {
          reservation_count: queueArtifact.details.reservation_count ?? null,
          stay_statuses: (queueArtifact.details.stays || [])
            .map((s) => s?.status)
            .filter(Boolean),
        }
      : null,
  };
}

export function platformAuthHeader(senderKey) {
  // Documented expectation from prior Hostex↔routine notes: platform webhook
  // uses Authorization Bearer with the panel sender key. Agent never reads the
  // key; VPS file is filled by user/酒店微店 after panel copy.
  return { Authorization: `Bearer ${senderKey}` };
}

export async function postWake({ url, senderKey, body, fetchImpl }) {
  const fetchFn = fetchImpl || globalThis.fetch;
  const resp = await fetchFn(url, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      Accept: "application/json",
      ...platformAuthHeader(senderKey),
    },
    body: JSON.stringify(body),
  });
  const text = await resp.text().catch(() => "");
  return { status: resp.status, ok: resp.status >= 200 && resp.status < 300, text: text.slice(0, 500) };
}

function listQueueFiles(dir) {
  if (!fs.existsSync(dir)) return [];
  return fs
    .readdirSync(dir)
    .filter((f) => f.endsWith(".json") && !f.endsWith(".tmp"))
    .map((f) => path.join(dir, f))
    .sort();
}

function moveTo(dir, filePath, suffix = "") {
  ensureDir(dir);
  const base = path.basename(filePath);
  const dest = path.join(dir, suffix ? `${base}${suffix}` : base);
  fs.renameSync(filePath, dest);
  return dest;
}

export async function processOneFile(filePath, runtime) {
  const raw = fs.readFileSync(filePath, "utf8");
  let artifact;
  try {
    artifact = JSON.parse(raw);
  } catch {
    moveTo(runtime.failDir, filePath, ".badjson");
    return { ok: false, reason: "bad_json" };
  }

  let body;
  try {
    body = buildWakeBody(artifact);
  } catch (e) {
    moveTo(runtime.failDir, filePath, ".reject");
    return { ok: false, reason: String(e?.message || e) };
  }

  // Dedupe check only — claim AFTER successful forward so transient HTTP
  // failures can be retried by moving file back to queue. Permanent 401s
  // should be fixed at token file; worker will keep failing until then.
  const seen = loadDedup(runtime.dedupFile);
  if (seen.includes(String(body.event.event_id))) {
    moveTo(runtime.doneDir, filePath, ".dup");
    return { ok: true, duplicate: true };
  }

  if (runtime.dryHttp) {
    claimWakeId(runtime.dedupFile, body.event.event_id);
    const dest = moveTo(runtime.doneDir, filePath, ".dry");
    return { ok: true, dry: true, body, dest };
  }

  const result = await postWake({
    url: runtime.url,
    senderKey: runtime.token,
    body,
    fetchImpl: runtime.fetchImpl,
  });
  if (!result.ok) {
    // Do not claim event_id; leave in fail dir for ops to re-queue after fix.
    moveTo(runtime.failDir, filePath, `.http${result.status}`);
    return { ok: false, http_status: result.status, body };
  }
  claimWakeId(runtime.dedupFile, body.event.event_id);
  const dest = moveTo(runtime.doneDir, filePath);
  return { ok: true, http_status: result.status, dest, event_id: body.event.event_id };
}

export function createRuntime(opts = {}) {
  const dryHttp = opts.dryHttp ?? DRY_HTTP;
  let url = opts.url;
  let token = opts.token;
  if (!dryHttp) {
    url = url ?? readSecretFile(opts.urlFile || URL_FILE);
    token = token ?? readSecretFile(opts.tokenFile || TOKEN_FILE);
  } else {
    url = url || "https://example.invalid/routine-webhook";
    token = token || "dry-token";
  }
  return {
    queueDir: opts.queueDir || QUEUE_DIR,
    doneDir: opts.doneDir || DONE_DIR,
    failDir: opts.failDir || FAIL_DIR,
    dedupFile: opts.dedupFile || DEDUP_FILE,
    url,
    token,
    dryHttp,
    fetchImpl: opts.fetchImpl,
  };
}

export async function drainOnce(runtime) {
  const files = listQueueFiles(runtime.queueDir);
  const results = [];
  for (const f of files) {
    results.push(await processOneFile(f, runtime));
  }
  return results;
}

async function loop() {
  const runtime = createRuntime();
  ensureDir(runtime.queueDir);
  ensureDir(runtime.doneDir);
  ensureDir(runtime.failDir);
  console.log(
    JSON.stringify({
      ok: true,
      role: "queue-to-platform-worker",
      queueDir: runtime.queueDir,
      dryHttp: runtime.dryHttp,
      once: ONCE,
      note: "Never logs URL path secrets or token values.",
    }),
  );
  for (;;) {
    try {
      await drainOnce(runtime);
    } catch (e) {
      console.error(JSON.stringify({ level: "error", error: String(e?.message || e) }));
    }
    if (ONCE) break;
    await new Promise((r) => setTimeout(r, POLL_MS));
  }
}

const isDirect =
  process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isDirect) loop();
