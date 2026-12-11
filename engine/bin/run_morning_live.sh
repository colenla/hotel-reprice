#!/usr/bin/env bash
# Platform routine entry — morning 08:00 Asia/Shanghai gated live write
# Parent CreateRoutine only. Requires LLM artifact path (arg1 or ARTIFACT_JSON).
# Usage: run_morning_live.sh [ARTIFACT_JSON] [AS_OF_YYYY-MM-DD]
# Optional env: INVENTORY_BEFORE_JSON INVENTORY_NOW_JSON LIVE_MEITUAN_JSON
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ART="${1:-${ARTIFACT_JSON:-}}"
AS_OF="${2:-}"
EXTRA=()
if [[ -n "${INVENTORY_BEFORE_JSON:-}" ]]; then EXTRA+=(--inventory-before-json "$INVENTORY_BEFORE_JSON"); fi
if [[ -n "${INVENTORY_NOW_JSON:-}" ]]; then EXTRA+=(--inventory-now-json "$INVENTORY_NOW_JSON"); fi
if [[ -n "${LIVE_MEITUAN_JSON:-}" ]]; then EXTRA+=(--live-meituan-json "$LIVE_MEITUAN_JSON"); fi
if [[ -z "$ART" ]]; then
  echo '{"error":"missing_llm_artifact","hint":"pass artifact path or ARTIFACT_JSON"}' >&2
  exit 5
fi
ARGS=(--artifact-json "$ART" --live)
if [[ -n "$AS_OF" ]]; then ARGS+=(--as-of "$AS_OF"); fi
exec python3 "$ROOT/bin/live_morning_write.py" "${ARGS[@]}" "${EXTRA[@]}"
