#!/usr/bin/env node
/**
 * Hostex China OpenAPI READONLY forwarder for domestic VPS (YOUR_VPS_HOST).
 *
 * Forwards ONLY GET:
 *   /room_types /reservations /properties /availabilities
 * to https://api.myhostex.com/v3
 *
 * Hostex token: local file only (default /etc/keyi-hostex-readonly.token, root:root 0600).
 * Caller auth: separate Bearer token file (default /etc/keyi-hostex-readonly-proxy-auth.token).
 * NEVER reuse weidian KEYI_PRICING_PUSH_TOKEN / /etc/keyi-pricing-push.token.
 *
 * Hard-blocks POST /listings/prices and inventory/restrictions/webhook paths.
 * Never logs token values.
 */
import http from "node:http";
import fs from "node:fs";
import crypto from "node:crypto";
import { URL, pathToFileURL } from "node:url";

const UPSTREAM = (process.env.UPSTREAM_BASE || "https://api.myhostex.com/v3").replace(/\/$/, "");
const LISTEN_HOST = process.env.LISTEN_HOST || "127.0.0.1";
const LISTEN_PORT = Number(process.env.LISTEN_PORT || 8787);
const HOSTEX_TOKEN_FILE =
  process.env.HOSTEX_READONLY_TOKEN_FILE || "/etc/keyi-hostex-readonly.token";
const PROXY_AUTH_FILE =
  process.env.PROXY_AUTH_TOKEN_FILE || "/etc/keyi-hostex-readonly-proxy-auth.token";

export const ALLOWED_GET_PATHS = new Set([
  "/room_types",
  "/reservations",
  "/properties",
  "/availabilities",
]);

export function normalizePath(pathname) {
  let p = pathname || "/";
  if (!p.startsWith("/")) p = "/" + p;
  if (p.length > 1 && p.endsWith("/")) p = p.slice(0, -1);
  return p;
}

export function isHardBlocked(method, pathname) {
  const m = String(method || "GET").toUpperCase();
  const p = normalizePath(pathname);
  if (m !== "GET" && m !== "HEAD") return true;
  if (p.includes("listings/prices")) return true;
  if (p.includes("inventories") || p.includes("restrictions") || p.includes("webhooks")) return true;
  // only exact allowlisted GET paths
  return !ALLOWED_GET_PATHS.has(p);
}

function readSecretFile(path) {
  const raw = fs.readFileSync(path, "utf8").trim();
  if (!raw) throw new Error(`empty secret file`);
  return raw;
}

function safeEqual(a, b) {
  const ba = Buffer.from(String(a));
  const bb = Buffer.from(String(b));
  if (ba.length !== bb.length) return false;
  return crypto.timingSafeEqual(ba, bb);
}

function extractBearer(req) {
  const h = req.headers["authorization"] || "";
  const m = String(h).match(/^Bearer\s+(.+)$/i);
  return m ? m[1].trim() : "";
}

function scrub(text, secrets) {
  let out = String(text ?? "");
  for (const s of secrets) {
    if (s && out.includes(s)) out = out.split(s).join("***");
  }
  return out;
}

export function createProxyServer(opts = {}) {
  const hostexToken = opts.hostexToken ?? readSecretFile(HOSTEX_TOKEN_FILE);
  const proxyAuth = opts.proxyAuth ?? readSecretFile(PROXY_AUTH_FILE);
  const upstreamBase = (opts.upstreamBase || UPSTREAM).replace(/\/$/, "");
  const fetchImpl = opts.fetchImpl || globalThis.fetch;
  const secrets = [hostexToken, proxyAuth];

  const server = http.createServer(async (req, res) => {
    try {
      const method = (req.method || "GET").toUpperCase();
      const u = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);
      const pathname = normalizePath(u.pathname);

      if (pathname === "/healthz") {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ ok: true, role: "hostex-readonly-proxy" }));
        return;
      }

      const bearer = extractBearer(req);
      if (!bearer || !safeEqual(bearer, proxyAuth)) {
        res.writeHead(401, { "content-type": "application/json" });
        res.end(JSON.stringify({ error_code: 401, error_msg: "proxy auth failed" }));
        return;
      }

      if (isHardBlocked(method, pathname)) {
        res.writeHead(403, { "content-type": "application/json" });
        res.end(
          JSON.stringify({
            error_code: 403,
            error_msg: "blocked by hostex-readonly-proxy allowlist",
            method,
            path: pathname,
          }),
        );
        return;
      }

      const upstreamUrl = upstreamBase + pathname + (u.search || "");
      const upstreamResp = await fetchImpl(upstreamUrl, {
        method: "GET",
        headers: {
          "Hostex-Access-Token": hostexToken,
          Accept: "application/json",
          "User-Agent": "keyi-hostex-readonly-proxy/20261119",
        },
      });
      const buf = Buffer.from(await upstreamResp.arrayBuffer());
      const text = scrub(buf.toString("utf8"), secrets);
      res.writeHead(upstreamResp.status, {
        "content-type": upstreamResp.headers.get("content-type") || "application/json",
        "x-keyi-proxy": "hostex-readonly",
      });
      res.end(text);
    } catch (e) {
      const msg = scrub(e?.message || String(e), secrets);
      res.writeHead(502, { "content-type": "application/json" });
      res.end(JSON.stringify({ error_code: 502, error_msg: msg }));
    }
  });

  return server;
}

function main() {
  const server = createProxyServer();
  server.listen(LISTEN_PORT, LISTEN_HOST, () => {
    console.log(
      JSON.stringify({
        listening: `${LISTEN_HOST}:${LISTEN_PORT}`,
        upstream: UPSTREAM,
        allow: [...ALLOWED_GET_PATHS],
        note: "Hostex token loaded from local file; not logged",
      }),
    );
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main();
}
