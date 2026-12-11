#!/bin/sh
# Resident watch for a box whose PID 1 is tini and has no systemd.
# Does not POST by itself. SSH apply on the VPS must use python3.11, not /usr/bin/python3.
set -eu
inbox=${KEYI_TRANSPORT_INBOX:-${KEYI_TRANSPORT_INBOX:-/var/lib/hostex-reprice/ministore-inbox}}
target=${KEYI_TRANSPORT_SSH_TARGET:-YOUR_VPS_USER@YOUR_VPS_HOST}
py=${KEYI_TRANSPORT_PYTHON:-/usr/bin/python3.11}
if ! "$py" -c 'import sys; raise SystemExit(0 if sys.version_info>=(3, 11) else 1)'; then
  echo "运输解释器低于 3.11。拒绝回落到系统 python3。" >&2
  exit 1
fi
cd /opt/keyi-pricing-transport
exec "$py" -m keyi_pricing_transport.cli watch --inbox "$inbox" --ssh-target "$target" --interval 5
