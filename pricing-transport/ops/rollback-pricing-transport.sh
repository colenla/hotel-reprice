#!/bin/sh
# Stop the new transport. Do not turn the frozen adapter timer back on.
set -eu
if [ "$(id -u)" -ne 0 ]; then
  echo "需要 root。"
  exit 1
fi
systemctl disable --now keyi-pricing-transport-watch.service 2>/dev/null || true
systemctl disable --now keyi-pricing-transport-apply.service 2>/dev/null || true
rm -f /etc/systemd/system/keyi-pricing-transport-watch.service /etc/systemd/system/keyi-pricing-transport-apply.service
systemctl daemon-reload
if systemctl is-enabled keyi-pricing-adapter.timer >/dev/null 2>&1; then
  echo "回滚没有启用旧 timer，但它现在是 enabled。请继续保持 disabled，避免 72 格冻结包覆盖。"
  exit 1
fi
echo "运输单元已停。旧 15 分钟 timer 没有被打开。/var/lib/keyi-pricing-transport 里的 ACK 仍留着供核对。"
