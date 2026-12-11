import assert from "node:assert/strict";
import { createProxyServer } from "../src/hostex-readonly-proxy.mjs";

const hostexToken = "TEST_HOSTEX_PLACEHOLDER";
const proxyAuth = "TEST_PROXY_AUTH_PLACEHOLDER";
let upstreamCalls = [];

const fetchImpl = async (url, init) => {
  upstreamCalls.push({ url, method: init.method, headers: init.headers });
  // ensure hostex header present but we never print it in assertions as full value length only
  assert.equal(init.headers["Hostex-Access-Token"], hostexToken);
  return new Response(JSON.stringify({ error_code: 200, data: { ok: true } }), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
};

const server = createProxyServer({ hostexToken, proxyAuth, fetchImpl, upstreamBase: "https://api.myhostex.com/v3" });
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const { port } = server.address();

async function hit(path, { method = "GET", token = proxyAuth } = {}) {
  const resp = await fetch(`http://127.0.0.1:${port}${path}`, {
    method,
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  const text = await resp.text();
  return { status: resp.status, text, json: JSON.parse(text) };
}

// auth fail
{
  const r = await hit("/reservations?limit=1", { token: "wrong" });
  assert.equal(r.status, 401);
}
// block prices
{
  const r = await hit("/listings/prices", { method: "POST" });
  assert.equal(r.status, 403);
  assert.match(r.text, /blocked/);
}
// allow reservations
{
  upstreamCalls = [];
  const r = await hit("/reservations?offset=0&limit=1");
  assert.equal(r.status, 200);
  assert.equal(r.json.error_code, 200);
  assert.equal(upstreamCalls.length, 1);
  assert.match(upstreamCalls[0].url, /\/reservations\?offset=0&limit=1$/);
}
// response scrub: if upstream echoed secret, scrub
{
  const fetchEcho = async () =>
    new Response(JSON.stringify({ error_code: 200, leak: hostexToken }), { status: 200 });
  server.close();
  const server2 = createProxyServer({ hostexToken, proxyAuth, fetchImpl: fetchEcho });
  await new Promise((r) => server2.listen(0, "127.0.0.1", r));
  const p2 = server2.address().port;
  const resp = await fetch(`http://127.0.0.1:${p2}/properties`, {
    headers: { Authorization: `Bearer ${proxyAuth}` },
  });
  const text = await resp.text();
  assert.equal(text.includes(hostexToken), false);
  assert.match(text, /\*\*\*/);
  server2.close();
}

console.log(JSON.stringify({ ok: true, http_tests: true }));
