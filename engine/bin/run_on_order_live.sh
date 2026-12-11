#!/usr/bin/env bash
# On-order LIVE wrapper. Extra args (e.g. --require-cycle-owner TOKEN) are forwarded.
# Usage: run_on_order_live.sh /path/event.json /path/artifact.json [--require-cycle-owner TOKEN]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
EV="${1:?event json required}"
ART="${2:?artifact json required}"
shift 2 || true
exec python3 "$ROOT/bin/live_on_order_write.py" --event-json "$EV" --artifact-json "$ART" --live --persist-protection "$@"
