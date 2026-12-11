#!/usr/bin/env bash
# Platform routine DRAFT — morning 08:00 Asia/Shanghai history recompute (DRY-RUN)
# DO NOT CreateRoutine with --live. Acceptance first.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AS_OF="${1:-}"
if [[ -n "$AS_OF" ]]; then
  exec python3 "$ROOT/bin/morning_recompute.py" --as-of "$AS_OF"
else
  exec python3 "$ROOT/bin/morning_recompute.py"
fi
