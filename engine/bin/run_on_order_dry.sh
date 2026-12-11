#!/usr/bin/env bash
# Called after readonly order monitor detects changes — DRY-RUN decision only
# Usage: run_on_order_dry.sh /path/to/event.json [/path/to/artifact.json]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
EV="${1:?event json required}"
ART="${2:-}"
if [[ -n "$ART" ]]; then
  exec python3 "$ROOT/bin/on_order_decide.py" --event-json "$EV" --artifact-json "$ART"
else
  exec python3 "$ROOT/bin/on_order_decide.py" --event-json "$EV"
fi
