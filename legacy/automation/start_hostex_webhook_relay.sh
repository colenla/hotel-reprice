#!/usr/bin/env bash
# Start Hostex webhook receiver + public HTTPS relay.
# Prefer smee.io (stable channel URL) because cloudflared edge is blocked on this box
# (SAND egress: QUIC/TCP 7844 + HTTP2 TLS to argotunnel fail). cloudflared tried as fallback.
set -euo pipefail

# 默认走监管进程（崩溃自动拉起，不重新注册 Hostex）。
# 仅当需要旧版一次性启动脚本时：HOSTEX_WEBHOOK_USE_LEGACY=1 或传入 --legacy
if [[ "${HOSTEX_WEBHOOK_USE_LEGACY:-0}" != "1" && "${1:-}" != "--legacy" ]]; then
  exec python3 "$(cd "$(dirname "$0")" && pwd)/hostex_webhook_supervisor.py" ensure
fi

AUTOMATION="
"$(cd "$(dirname "$0")" && pwd)"
cd "$AUTOMATION"
PORT="${HOSTEX_WEBHOOK_PORT:-8787}"
HOST="${HOSTEX_WEBHOOK_HOST:-127.0.0.1}"
STATE="$AUTOMATION/hostex_webhook_relay.json"
LOG_DIR="$AUTOMATION/logs"
SERVER_LOG="$LOG_DIR/hostex_webhook.log"
TUNNEL_LOG="$LOG_DIR/tunnel.log"
PID_DIR="$AUTOMATION/run"
SECRET_FILE="config/secrets/hostex-webhook-secret"
TOKEN_FILE="config/secrets/hostex-access-token"
SMEE_CHANNEL_FILE="$PID_DIR/smee_channel.url"
REGISTER="${HOSTEX_WEBHOOK_REGISTER:-1}"
TUNNEL_MODE="${HOSTEX_TUNNEL_MODE:-smee}"  # smee | cloudflared

mkdir -p "$LOG_DIR" "$PID_DIR" "${HOSTEX_SECRETS_DIR:-./config/secrets}"

if [[ ! -f "$TOKEN_FILE" ]]; then
  echo "missing Hostex token at $TOKEN_FILE" >&2
  exit 1
fi

stop_pidfile() {
  local f="$1"
  if [[ -f "$f" ]]; then
    local old
    old=$(cat "$f" || true)
    if [[ -n "${old:-}" ]] && kill -0 "$old" 2>/dev/null; then
      # kill process group children for npm wrappers
      kill "$old" 2>/dev/null || true
      pkill -P "$old" 2>/dev/null || true
      sleep 0.5
    fi
  fi
}

stop_pidfile "$PID_DIR/server.pid"
stop_pidfile "$PID_DIR/tunnel.pid"
pkill -f 'smee-client' 2>/dev/null || true
pkill -f 'cloudflared tunnel --url' 2>/dev/null || true
if command -v fuser >/dev/null 2>&1; then
  fuser -k "${PORT}/tcp" 2>/dev/null || true
fi

export HOSTEX_WEBHOOK_HOST="$HOST"
export HOSTEX_WEBHOOK_PORT="$PORT"

if [[ ! -f "$SECRET_FILE" ]]; then
  python3 - <<'PY'
import secrets
from pathlib import Path
p = Path("config/secrets/hostex-webhook-secret")
p.write_text(secrets.token_urlsafe(32)); p.chmod(0o600)
print("wrote temporary webhook secret")
PY
fi

nohup python3 "$AUTOMATION/hostex_webhook_server.py" >>"$SERVER_LOG" 2>&1 &
echo $! >"$PID_DIR/server.pid"
sleep 0.8
if ! kill -0 "$(cat "$PID_DIR/server.pid")" 2>/dev/null; then
  echo "server failed; see $SERVER_LOG" >&2
  exit 1
fi

PUBLIC_URL=""
TUNNEL_KIND=""

start_smee() {
  local channel=""
  if [[ -f "$SMEE_CHANNEL_FILE" ]]; then
    channel=$(cat "$SMEE_CHANNEL_FILE" | tr -d '\r\n')
  fi
  if [[ -z "$channel" ]]; then
    channel=$(curl -sS -o /dev/null -w '%{redirect_url}' [REDACTED_ENDPOINT_URL] || true)
  fi
  if [[ -z "$channel" || "$channel" != [REDACTED_ENDPOINT_URL] ]]; then
    echo "failed to allocate smee channel" >&2
    return 1
  fi
  echo "$channel" >"$SMEE_CHANNEL_FILE"
  : >"$TUNNEL_LOG"
  nohup npx --yes smee-client -u "$channel" -t "http://${HOST}:${PORT}/hostex-webhook" >>"$TUNNEL_LOG" 2>&1 &
  echo $! >"$PID_DIR/tunnel.pid"
  # wait for Connected
  for _ in $(seq 1 30); do
    if rg -q "Connected to|Forwarding" "$TUNNEL_LOG" 2>/dev/null; then
      PUBLIC_URL="$channel"
      TUNNEL_KIND="smee.io"
      return 0
    fi
    sleep 0.5
  done
  echo "smee client did not connect; see $TUNNEL_LOG" >&2
  return 1
}

start_cloudflared() {
  local bin="${CLOUDFLARED_BIN:-$(command -v cloudflared || true)}"
  if [[ -z "$bin" || ! -x "$bin" ]]; then
    return 1
  fi
  : >"$TUNNEL_LOG"
  nohup "$bin" tunnel --url "http://${HOST}:${PORT}" --protocol http2 --no-autoupdate >>"$TUNNEL_LOG" 2>&1 &
  echo $! >"$PID_DIR/tunnel.pid"
  for _ in $(seq 1 40); do
    PUBLIC_URL=$(python3 - <<'PY'
import re
from pathlib import Path
text = Path("legacy/automation/logs/tunnel.log").read_text(errors="ignore")
m = re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", text)
print(m[-1] if m else "")
PY
)
    if [[ -n "$PUBLIC_URL" ]]; then
      # still may not be connected — check for Registered or ERR
      if rg -q "Registered tunnel connection" "$TUNNEL_LOG" 2>/dev/null; then
        TUNNEL_KIND="cloudflared_quick"
        PUBLIC_URL="${PUBLIC_URL}/hostex-webhook"
        return 0
      fi
    fi
    sleep 0.5
  done
  return 1
}

if [[ "$TUNNEL_MODE" == "cloudflared" ]]; then
  start_cloudflared || start_smee || { echo "no tunnel" >&2; exit 2; }
else
  start_smee || start_cloudflared || { echo "no tunnel" >&2; exit 2; }
fi

WEBHOOK_URL="$PUBLIC_URL"
# For trycloudflare we already appended path; smee channel is the webhook URL as-is
if [[ "$TUNNEL_KIND" == "cloudflared_quick" && "$WEBHOOK_URL" != */hostex-webhook ]]; then
  WEBHOOK_URL="${PUBLIC_URL%/}/hostex-webhook"
fi

echo "tunnel=$TUNNEL_KIND webhook_url=$WEBHOOK_URL"

python3 - <<PY
import json
from datetime import datetime
from pathlib import Path
state_path = Path("$STATE")
state = {}
if state_path.exists():
    try: state = json.loads(state_path.read_text())
    except Exception: state = {}
stable = "$TUNNEL_KIND" == "smee.io"
state.update({
    "public_base_url": "$PUBLIC_URL",
    "webhook_url": "$WEBHOOK_URL",
    "tunnel": "$TUNNEL_KIND",
    "tunnel_stable": stable,
    "tunnel_note": "Prefer smee.io (stable channel in run/smee_channel.url). cloudflared often blocked on this box.",
    "tunnel_pid": int(Path("$PID_DIR/tunnel.pid").read_text().strip() or 0),
    "server_pid": int(Path("$PID_DIR/server.pid").read_text().strip() or 0),
    "server_port": int("$PORT"),
    "local_target": "http://$HOST:$PORT/hostex-webhook",
    "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S Asia/Shanghai"),
})
state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2))
print("wrote", state_path)
PY

if [[ "$REGISTER" == "1" ]]; then
  python3 "$AUTOMATION/register_hostex_webhook.py" --url "$WEBHOOK_URL"
fi

echo "server_pid=$(cat "$PID_DIR/server.pid") tunnel_pid=$(cat "$PID_DIR/tunnel.pid")"
echo "done"
