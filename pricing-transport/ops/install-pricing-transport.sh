#!/bin/sh
# Reviewable install. Does not enable the frozen 15-minute adapter timer.
set -eu
if [ "$(id -u)" -ne 0 ]; then
  echo "需要 root。"
  exit 1
fi
src=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
dest=/opt/keyi-pricing-transport
case "$dest" in
  /opt/keyi-plan-a|/opt/keyi-plan-a/*)
    echo "拒绝装进 Next 应用目录"
    exit 1
    ;;
esac
if systemctl is-enabled keyi-pricing-adapter.timer >/dev/null 2>&1; then
  echo "旧 keyi-pricing-adapter.timer 仍是 enabled。先保持它 disabled，不要在本脚本里打开。"
  exit 1
fi
mkdir -p "$dest" /var/lib/keyi-pricing-transport/delivery /var/lib/keyi-pricing-transport/incoming /var/lib/keyi-pricing-transport/run
cp -a "$src/keyi_pricing_transport" "$src/ops" "$src/README.md" "$dest/"
cp "$src/ops/watch-recoverable.sh" /var/lib/keyi-pricing-transport/run/watch-recoverable.sh
chmod 755 "$dest/ops/install-pricing-transport.sh" "$dest/ops/rollback-pricing-transport.sh" /var/lib/keyi-pricing-transport/run/watch-recoverable.sh
echo "没有重启已经在跑的 watch。执行者确认脚本后自行重启 /var/lib/keyi-pricing-transport/run/watch-recoverable.sh。"
cp "$src/ops/keyi-pricing-transport-watch.service" /etc/systemd/system/keyi-pricing-transport-watch.service
cp "$src/ops/keyi-pricing-transport-apply.service" /etc/systemd/system/keyi-pricing-transport-apply.service
chmod 644 /etc/systemd/system/keyi-pricing-transport-watch.service /etc/systemd/system/keyi-pricing-transport-apply.service
systemctl daemon-reload
echo "单元已安装，但没有 enable，也没有 POST。"
echo "box 上由执行者确认 SSH 后才 systemctl enable --now keyi-pricing-transport-watch.service。"
echo "VPS 上的 apply 由受管 SSH 调用 /usr/bin/python3.11。凭据只留在 /etc/keyi-pricing-push.token。"
echo "不要把远端命令改回 /usr/bin/python3。那是 3.6。"
echo "不要 systemctl enable keyi-pricing-adapter.timer。"
