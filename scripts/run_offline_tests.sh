#!/usr/bin/env bash
# Offline tests only. No live Hostex writes, no cron, no network-dependent official fixtures required.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export HOSTEX_POLICY_SKELETON="$ROOT/policy-skeleton"
export HOSTEX_MINISTORE_ROOM_MAP="$ROOT/engine/tests/fixtures/ministore_room_map.json"
export HOSTEX_LISTING_MAP="$ROOT/engine/tests/fixtures/listing_map.json"
export HOSTEX_TIKTOK_SYNC="$ROOT/engine/tests/fixtures/tiktok_price_sync.json"
export HOSTEX_CHAOTUAN_LISTINGS_FILE="$ROOT/config/chaotuan_listings.example.json"
export KEYI_TRANSPORT_WINDOW_FILE="$ROOT/config/ministore_window.example.json"
export WECHAT_NOTIFY_TARGET_JSON="$ROOT/wechat-notify/tests/fixtures/wechat-target.json"
export PYTHONPATH="$ROOT/engine${PYTHONPATH:+:$PYTHONPATH}"

echo "== policy-skeleton =="
python3 -m unittest discover -s policy-skeleton/tests -v

echo "== engine (core + available fixtures) =="
python3 -m unittest discover -s engine/tests -v

echo "== order-monitor =="
python3 -m unittest discover -s order-monitor/tests -v

echo "== wechat-notify =="
python3 -m unittest discover -s wechat-notify/tests -v

if [[ -d pricing-transport/tests ]]; then
  echo "== pricing-transport =="
  PYTHONPATH="$ROOT/pricing-transport${PYTHONPATH:+:$PYTHONPATH}" \
    python3 -m unittest discover -s pricing-transport/tests -v
fi

if command -v node >/dev/null 2>&1; then
  echo "== node components =="
  node readonly-proxy/tests/test_proxy_allowlist.mjs
  node readonly-proxy/tests/test_proxy_http.mjs
  node webhook-receiver/tests/test_receiver.mjs
  node webhook-bridge/tests/test_bridge.mjs
else
  echo "skip node tests (node not installed)"
fi

echo "OK: offline tests finished"
