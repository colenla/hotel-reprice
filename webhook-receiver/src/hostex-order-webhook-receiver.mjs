#!/usr/bin/env node
/**
 * Hostex / MyHost order-webhook receiver for 改价系统 (YOUR_VPS_HOST).
 *
 * Public path (recommended): POST /keyi-reprice/api/events/hostex-orders
 * Listens ONLY for: reservation_created | reservation_updated | reservation_cancelled
 *
 * Contract (official Hostex v3):
 * - Answer HTTP 2xx within connect≤3s / total≤5s, then do slow work async
 * - Verify Hostex-Webhook-Secret-Token against a local secret file
 * - Deduplicate by event_id (ULID shared across retries / URLs)
 * - Thin payload → optional GET /reservations for details
 * - NEVER write prices / inventories / restrictions / webhooks
 * - Do NOT IP-allowlist only; secret is the auth
 *
 * Distinct from:
 * - /keyi-test/api/events/hostex          (existing webhook id 6364)
 * - 127.0.0.1:8787 Hostex readonly proxy
 * - /keyi-test/api/pricing/weidian-final  (ministore push)
 * - /etc/keyi-pricing-push.token          (never reuse)
 */
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { URL, pathToFileURL } from "node:url";

export const ALLOWED_EVENTS = Object.freeze([
  "reservation_created",
  "reservation_updated",
  "reservation_cancelled",
]);
export const ALLOWED_EVENT_SET = new Set(ALLOWED_EVENTS);

export const DEFAULT_PATH = "/keyi-reprice/api/events/hostex-orders";
export const DEFAULT_LISTEN_HOST = "127.0.0.1";
export const DEFAULT_LISTEN_PORT = 8791;

const UPSTREAM = (process.env.UPSTREAM_BASE || "https://api.myhostex.com/v3").replace(/\/$/, "");
const LISTEN_HOST = process.env.LISTEN_HOST || DEFAULT_LISTEN_HOST;
const LISTEN_PORT = Number(process.env.LISTEN_PORT || DEFAULT_LISTEN_PORT);
const WEBHOOK_PATH = normalizePath(process.env.WEBHOOK_PATH || DEFAULT_PATH);
const SECRET_FILE =
  process.env.HOSTEX_ORDER_WEBHOOK_SECRET_FILE || "/etc/keyi-hostex-order-webhook.secret";
const HOSTEX_TOKEN_FILE =
  process.env.HOSTEX_READONLY_TOKEN_FILE || "/etc/keyi-hostex-readonly.token";
const QUEUE_DIR =
  process.env.ORDER_EVENT_QUEUE_DIR || "/var/lib/keyi-hostex-order-webhook/queue";
const DEDUP_FILE =
  process.env.ORDER_EVENT_DEDUP_FILE || "/var/lib/keyi-hostex-order-webhook/dedup.json";
const DEDUP_MAX = Number(process.env.ORDER_EVENT_DEDUP_MAX || 2000);
const OUTBOUND_URL = (process.env.ORDER_EVENT_OUTBOUND_URL || "").trim();
const OUTBOUND_TOKEN_FILE = (
  process.env.ORDER_EVENT_OUTBOUND_TOKEN_FILE || ""
).trim();
const FETCH_DETAILS = String(process.env.ORDER_EVENT_FETCH_DETAILS || "1") !== "0";
const BODY_LIMIT = Number(process.env.BODY_LIMIT_BYTES || 65536);

export function normalizePath(pathname) {
  let p = pathname || "/";
  if (!p.startsWith("/")) p = "/" + p;
  if (p.length > 1 && p.endsWith("/")) p = p.slice(0, -1);
  return p;
}

export function safeEqual(a, b) {
  const ba = Buffer.from(String(a ?? ""), "utf8");
  const bb = Buffer.from(String(b ?? ""), "utf8");
  if (ba.length !== bb.length) return false;
  return crypto.timingSafeEqual(ba, bb);
}

export function readSecretFile(filePath) {
  const raw = fs.readFileSync(filePath, "utf8").trim();
  if (!raw) throw new Error("empty secret file");
  return raw;
}

export function sanitizePayload(body) {
  const event = String(body?.event || "");
  const event_id = String(body?.event_id || "");
  const reservation_code = body?.reservation_code != null ? String(body.reservation_code) : null;
  const stay_code = body?.stay_code != null ? String(body.stay_code) : null;
  const property_id =
    body?.property_id == null || body?.property_id === ""
      ? null
      : Number.isFinite(Number(body.property_id))
        ? Number(body.property_id)
        : String(body.property_id);
  const timestamp = body?.timestamp != null ? String(body.timestamp) : null;
  const sub_event = body?.sub_event != null ? String(body.sub_event) : undefined;

  const out = {
    event,
    event_id,
    reservation_code,
    stay_code,
    property_id,
    timestamp,
  };
  if (sub_event) out.sub_event = sub_event;
  return out;
}

export function isAllowedReservationEvent(eventName) {
  return ALLOWED_EVENT_SET.has(String(eventName || ""));
}

/** Hard-deny anything that is not POST to the single webhook path (or GET /healthz). */
export function routeDecision(method, pathname) {
  const m = String(method || "GET").toUpperCase();
  const p = normalizePath(pathname);
  if (m === "GET" && p === "/healthz") return { ok: true, kind: "healthz" };
  if (m === "POST" && p === WEBHOOK_PATH) return { ok: true, kind: "webhook" };
  return { ok: false, kind: "deny", method: m, path: p };
}

function ensureDir(dir) {
  fs.mkdirSync(dir, { recursive: true, mode: 0o750 });
}

function loadDedup(filePath) {
  try {
    if (!fs.existsSync(filePath)) return [];
    const data = JSON.parse(fs.readFileSync(filePath, "utf8"));
    const ids = Array.isArray(data) ? data : data?.event_ids;
    return Array.isArray(ids) ? ids.map(String) : [];
  } catch {
    return [];
  }
}

function saveDedup(filePath, ids) {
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

function claimEventId(filePath, eventId) {
  const id = String(eventId || "");
  if (!id) return { duplicate: true, reason: "missing_event_id" };
  const ids = loadDedup(filePath);
  if (ids.includes(id)) return { duplicate: true, reason: "seen" };
  ids.push(id);
  saveDedup(filePath, ids);
  return { duplicate: false };
}

function queueFileName(sanitized) {
  const safeId = String(sanitized.event_id || "unknown").replace(/[^A-Za-z0-9_-]/g, "_");
  const ts = Date.now();
  return `${ts}_${safeId}.json`;
}

async function readBody(req, limit) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) {
      const err = new Error("body_too_large");
      err.code = "BODY_TOO_LARGE";
      throw err;
    }
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

async function fetchReservationDetails(sanitized, opts) {
  if (!opts.fetchDetails) return null;
  const code = sanitized.reservation_code;
  if (!code) return null;
  let token;
  try {
    token = readSecretFile(opts.hostexTokenFile);
  } catch {
    return { skipped: true, reason: "no_hostex_token_file" };
  }
  const url = `${opts.upstreamBase}/reservations?reservation_code=${encodeURIComponent(code)}`;
  const fetchImpl = opts.fetchImpl || globalThis.fetch;
  const resp = await fetchImpl(url, {
    method: "GET",
    headers: {
      Accept: "application/json",
      "Hostex-Access-Token": token,
    },
  });
  const text = await resp.text();
  let json = null;
  try {
    json = JSON.parse(text);
  } catch {
    json = null;
  }
  // Keep only coarse counters in the queued artifact — no guest PII fields.
  const reservations = json?.data?.reservations || json?.data || [];
  const list = Array.isArray(reservations) ? reservations : [];
  return {
    http_status: resp.status,
    reservation_count: list.length,
    // stay statuses only; strip guest/contact fields if present upstream
    stays: list.map((r) => ({
      reservation_code: r?.reservation_code ?? null,
      stay_code: r?.stay_code ?? r?.code ?? null,
      status: r?.status ?? null,
      check_in: r?.check_in ?? r?.check_in_date ?? null,
      check_out: r?.check_out ?? r?.check_out_date ?? null,
      property_id: r?.property_id ?? null,
      channel_type: r?.channel_type ?? r?.channel ?? null,
    })),
  };
}

async function forwardOutbound(sanitized, details, opts) {
  if (!opts.outboundUrl) return { skipped: true, reason: "no_outbound_url" };
  const fetchImpl = opts.fetchImpl || globalThis.fetch;
  const headers = {
    "content-type": "application/json",
    Accept: "application/json",
  };
  if (opts.outboundTokenFile) {
    try {
      const tok = readSecretFile(opts.outboundTokenFile);
      headers.Authorization = `Bearer ${tok}`;
    } catch {
      return { skipped: true, reason: "outbound_token_missing" };
    }
  }
  const body = {
    source: "keyi-hostex-order-webhook-receiver",
    received_at: new Date().toISOString(),
    event: sanitized,
    details_summary: details
      ? {
          http_status: details.http_status ?? null,
          reservation_count: details.reservation_count ?? null,
          stay_statuses: (details.stays || []).map((s) => s.status).filter(Boolean),
        }
      : null,
  };
  const resp = await fetchImpl(opts.outboundUrl, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
  return { http_status: resp.status };
}

async function processAsync(sanitized, opts) {
  const claim = claimEventId(opts.dedupFile, sanitized.event_id);
  if (claim.duplicate) {
    return { duplicate: true, reason: claim.reason };
  }

  let details = null;
  try {
    details = await fetchReservationDetails(sanitized, opts);
  } catch (e) {
    details = { error: "fetch_failed", message: String(e?.message || e) };
  }

  ensureDir(opts.queueDir);
  const artifact = {
    schema: "keyi.hostex.order_webhook.v1",
    received_at: new Date().toISOString(),
    event: sanitized,
    details,
    note:
      "Sanitized queue only. Feed existing on-order path separately. Never writes prices.",
  };
  const file = path.join(opts.queueDir, queueFileName(sanitized));
  const tmp = file + ".tmp";
  fs.writeFileSync(tmp, JSON.stringify(artifact, null, 2), { mode: 0o640 });
  fs.renameSync(tmp, file);

  let outbound = null;
  try {
    outbound = await forwardOutbound(sanitized, details, opts);
  } catch (e) {
    outbound = { error: "outbound_failed", message: String(e?.message || e) };
  }

  return { duplicate: false, queued: file, outbound };
}

function json(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store",
  });
  res.end(body);
}

export function createReceiver(opts = {}) {
  const secret =
    opts.secret ??
    (() => {
      try {
        return readSecretFile(opts.secretFile || SECRET_FILE);
      } catch {
        return "";
      }
    })();

  const runtime = {
    webhookPath: normalizePath(opts.webhookPath || WEBHOOK_PATH),
    secret,
    secretFile: opts.secretFile || SECRET_FILE,
    hostexTokenFile: opts.hostexTokenFile || HOSTEX_TOKEN_FILE,
    queueDir: opts.queueDir || QUEUE_DIR,
    dedupFile: opts.dedupFile || DEDUP_FILE,
    outboundUrl: (opts.outboundUrl ?? OUTBOUND_URL) || "",
    outboundTokenFile: (opts.outboundTokenFile ?? OUTBOUND_TOKEN_FILE) || "",
    fetchDetails: opts.fetchDetails ?? FETCH_DETAILS,
    upstreamBase: (opts.upstreamBase || UPSTREAM).replace(/\/$/, ""),
    fetchImpl: opts.fetchImpl || globalThis.fetch,
    onAsync: opts.onAsync, // test hook
    schedule: opts.schedule || ((fn) => setImmediate(fn)),
  };

  const server = http.createServer(async (req, res) => {
    try {
      const method = (req.method || "GET").toUpperCase();
      const u = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);
      const pathname = normalizePath(u.pathname);

      // healthz uses fixed path regardless of WEBHOOK_PATH
      if (method === "GET" && pathname === "/healthz") {
        json(res, 200, {
          ok: true,
          role: "hostex-order-webhook-receiver",
          path: runtime.webhookPath,
          events: ALLOWED_EVENTS,
        });
        return;
      }

      if (!(method === "POST" && pathname === runtime.webhookPath)) {
        // Prefer 405/403 over 404/410 so Hostex does not pause the endpoint.
        const status = method === "POST" ? 403 : 405;
        json(res, status, {
          error_code: status,
          error_msg: "denied",
          method,
          path: pathname,
        });
        return;
      }

      if (!runtime.secret) {
        // Misconfigured: still 2xx-class avoided — use 503 so ops notice,
        // but NOT 404/410 (those pause the URL). Official: 5xx counts delivered.
        json(res, 503, { error_code: 503, error_msg: "secret_not_configured" });
        return;
      }

      const headerToken =
        req.headers["hostex-webhook-secret-token"] ||
        req.headers["Hostex-Webhook-Secret-Token"] ||
        "";
      if (!safeEqual(headerToken, runtime.secret)) {
        // 401 counts as delivered (no retry). Do not use 404/410.
        json(res, 401, { error_code: 401, error_msg: "invalid_secret" });
        return;
      }

      let raw;
      try {
        raw = await readBody(req, BODY_LIMIT);
      } catch (e) {
        if (e?.code === "BODY_TOO_LARGE") {
          json(res, 413, { error_code: 413, error_msg: "body_too_large" });
          return;
        }
        throw e;
      }

      let body;
      try {
        body = JSON.parse(raw.toString("utf8") || "{}");
      } catch {
        // Acknowledge parse failure with 2xx? Prefer 400 — counts delivered, no retry.
        json(res, 400, { error_code: 400, error_msg: "invalid_json" });
        return;
      }

      const sanitized = sanitizePayload(body);
      if (!sanitized.event_id) {
        json(res, 400, { error_code: 400, error_msg: "missing_event_id" });
        return;
      }

      // Unknown / non-order events: ACK 2xx and drop (do not 404 — pause risk).
      if (!isAllowedReservationEvent(sanitized.event)) {
        json(res, 200, { ok: true, ignored: true, event: sanitized.event });
        return;
      }

      // CRITICAL: acknowledge immediately, then async work.
      json(res, 200, { ok: true, accepted: true, event_id: sanitized.event_id });

      runtime.schedule(() => {
        const job = processAsync(sanitized, runtime);
        if (typeof runtime.onAsync === "function") {
          Promise.resolve(job).then(runtime.onAsync).catch(runtime.onAsync);
        } else {
          Promise.resolve(job).catch((err) => {
            console.error(
              JSON.stringify({
                level: "error",
                msg: "async_process_failed",
                error: String(err?.message || err),
              }),
            );
          });
        }
      });
    } catch (err) {
      console.error(
        JSON.stringify({
          level: "error",
          msg: "handler_failed",
          error: String(err?.message || err),
        }),
      );
      if (!res.headersSent) {
        json(res, 500, { error_code: 500, error_msg: "internal" });
      }
    }
  });

  return server;
}

function main() {
  const server = createReceiver();
  server.listen(LISTEN_PORT, LISTEN_HOST, () => {
    console.log(
      JSON.stringify({
        ok: true,
        listen: `${LISTEN_HOST}:${LISTEN_PORT}`,
        path: WEBHOOK_PATH,
        events: ALLOWED_EVENTS,
        note: "Put nginx/caddy TLS in front; keep this process on loopback.",
      }),
    );
  });
}

const isDirect =
  process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isDirect) main();
