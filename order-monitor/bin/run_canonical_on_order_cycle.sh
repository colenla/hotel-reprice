#!/usr/bin/env bash
# Canonical cycle shared by 5-min poll AND webhook wake (hint only).
# 1) mutex  2) full official readonly monitor (updates pending then fingerprints)
# Agent then drains pending → LLM → live write (see PRODUCTION_ROUTINES.md).
# Never prices from webhook JSON payload.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec "$ROOT/bin/run_order_monitor.sh" "$@"
