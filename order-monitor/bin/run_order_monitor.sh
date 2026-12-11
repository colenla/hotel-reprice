#!/usr/bin/env bash
# Platform routine entry — read-only order monitor (no price writes)
# Suggested cadence: every 5 minutes (near-realtime), 7 days/week for hotel ops
#   e.g. cron expression for parent: */5 8-23 * * *   OR  */5 * * * * if 24h watch approved
# Exit: 0=no changes (stay silent); 1=has changes (notify); 2=auth; 3=API; 5=bad
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONUNBUFFERED=1
exec "$ROOT/bin/with_on_order_mutex.sh" python3 "$ROOT/bin/order_monitor_readonly.py" --deliver "$@"
