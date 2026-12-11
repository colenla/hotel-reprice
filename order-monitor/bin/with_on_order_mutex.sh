#!/usr/bin/env bash
# Exclusive mutex for canonical on-order cycle (webhook hint + 5-min poll).
# Separate monitor mutex: NEVER hold pipeline_sync.LOCK_PATH across exec.
# Python opens its own pipeline flock when appending pending.
# Cross-CLI LLM→writer ownership is production_cycle_lease.json (not this flock).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOCK="${ON_ORDER_MONITOR_LOCK:-$ROOT/state/on_order_monitor.lock}"
WAIT_S="${ON_ORDER_MUTEX_WAIT_S:-180}"
mkdir -p "$(dirname "$LOCK")"
exec 9>>"$LOCK"
if ! flock -w "$WAIT_S" 9; then
  echo "{\"error\":\"on_order_mutex_timeout\",\"lock\":\"$LOCK\",\"wait_s\":$WAIT_S}" >&2
  exit 5
fi
printf 'pid=%s ts=%s\n' "$$" "$(date -Iseconds)" >&9 || true
exec "$@"
