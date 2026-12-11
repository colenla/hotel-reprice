# Routine entry — read-only order monitor

## Command
```bash
./order-monitor/bin/run_canonical_on_order_cycle.sh
# (mutex + same as run_order_monitor.sh; prefer this for webhook+cron)
```

## Suggested schedule (parent creates UpdateRoutine; this file does not create it)
- Near-realtime: `*/5 * * * *` Asia/Shanghai (hotel sells 7 days) **or** `*/5 8-23 * * *` if quiet hours preferred
- Interval is **near-realtime**, not proven second-level webhook latency

## Exit codes
| code | meaning | routine UX |
|------|---------|------------|
| 0 | OK, no stay fingerprint changes | stay silent |
| 1 | OK, new/updated/cancelled detected | notify user with deliverable summary |
| 2 | auth | alert |
| 3 | API/network | alert |
| 5 | bad invocation / unexpected | alert |

## Guarantees
- GET only (`/reservations`, `/room_types`, `/availabilities`)
- No POST /listings/prices; no webhook/config changes
- No guest name/phone/listing id in `/workspace/deliverables/...`
- Does not invent prices; suggestions are suggest_only + pending params


See docs/PRODUCTION_ROUTINES.md and WEBHOOK_PRODUCTION_WIRING.md for production wiring.
