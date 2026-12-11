import assert from "node:assert/strict";
import { isHardBlocked, normalizePath, ALLOWED_GET_PATHS } from "../src/hostex-readonly-proxy.mjs";

assert.equal(normalizePath("/reservations/"), "/reservations");
assert.equal(isHardBlocked("GET", "/reservations"), false);
assert.equal(isHardBlocked("GET", "/room_types"), false);
assert.equal(isHardBlocked("GET", "/properties"), false);
assert.equal(isHardBlocked("GET", "/availabilities"), false);
assert.equal(isHardBlocked("POST", "/listings/prices"), true);
assert.equal(isHardBlocked("GET", "/listings/prices"), true);
assert.equal(isHardBlocked("POST", "/reservations"), true);
assert.equal(isHardBlocked("GET", "/webhooks"), true);
assert.equal(isHardBlocked("GET", "/listings/inventories"), true);
assert.equal(isHardBlocked("GET", "/listings/restrictions"), true);
assert.equal(isHardBlocked("GET", "/something"), true);
assert.ok(ALLOWED_GET_PATHS.has("/availabilities"));
console.log(JSON.stringify({ ok: true, n_allow: ALLOWED_GET_PATHS.size }));
