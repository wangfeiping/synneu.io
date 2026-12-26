#!/usr/bin/env bash
# 安装 Tailscale 并注册为系统服务：开机就启动，不需要登录桌面。Ubuntu 和 Mac（Apple 芯片）通用，可重复执行。
#   sudo ./install-tailscale.sh          安装、启动，并显示登录网址
#   ./install-tailscale.sh check         只检查，不改动
# Mac 上先编译：~/synneu/server/build.sh tailscale（图形版要登录桌面后才运行，所以用开源版）。
# 不接管系统 DNS，不接受别的设备发布的路由，避免影响现有服务。
set -euo pipefail
OS=$(uname -s) LABEL=com.tailscale.tailscaled
PLIST=/Library/LaunchDaemons/$LABEL.plist
export PATH="/usr/local/bin:$PATH"

check() {
  local bad=0
  ok() { echo "✔ $1"; }
  no() { echo "✘ $1"; bad=1; }
  if [[ $OS == Darwin ]]; then
    [[ -f $PLIST ]] && launchctl print "system/$LABEL" 2>/dev/null | grep -q 'state = running' \
      && ok "系统服务在运行，开机自动启动" || no "系统服务没有运行"
    [[ $(fdesetup status) == *Off* ]] && ok "FileVault 关闭，重启后不用输密码" || no "FileVault 已开启：重启后要先解锁硬盘，服务才会启动"
    pmset -g | grep -Eq '^ *autorestart +1' && ok "断电恢复后自动开机" || no "没有开启断电恢复后自动开机（sudo pmset -a autorestart 1）"
  else
    systemctl is-enabled -q tailscaled 2>/dev/null && systemctl is-active -q tailscaled \
      && ok "系统服务在运行，开机自动启动" || no "系统服务没有运行或没有设为开机启动"
    echo "· 断电恢复后自动开机要在主板 BIOS 里设置，脚本查不到"
  fi
  local ip
  if ip=$(tailscale ip -4 2>/dev/null) && [[ -n $ip ]]; then ok "已登录，地址 $ip"; else no "还没有登录 Tailscale"; fi
  return $bad
}

[[ ${1:-} == check ]] && { check; exit; }
[[ $EUID == 0 ]] || { echo "请用 sudo 执行"; exit 1; }

if [[ $OS == Darwin ]]; then
  HOME_DIR=$(dscl . -read "/Users/${SUDO_USER:?请用 sudo 执行}" NFSHomeDirectory | awk '{print $2}')
  BIN=$HOME_DIR/synneu/server/bin
  [[ -x $BIN/tailscaled && -x $BIN/tailscale ]] || { echo "先执行 ~/synneu/server/build.sh tailscale"; exit 1; }
  # 系统服务以 root 运行，程序放到只有 root 能改的目录
  mkdir -p /usr/local/bin
  for f in tailscale tailscaled; do
    install -o root -g wheel -m 755 "$BIN/$f" "/usr/local/bin/$f.new"
    mv -f "/usr/local/bin/$f.new" "/usr/local/bin/$f"
  done
  cat > "$PLIST" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/usr/local/bin/tailscaled</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>/var/log/tailscaled.log</string>
</dict></plist>
P
  chown root:wheel "$PLIST"; chmod 644 "$PLIST"
  launchctl bootout "system/$LABEL" 2>/dev/null || true
  for _ in {1..20}; do launchctl print "system/$LABEL" >/dev/null 2>&1 || break; sleep 0.5; done
  launchctl enable "system/$LABEL"
  launchctl bootstrap system "$PLIST"
else
  . /etc/os-release
  [[ $ID == ubuntu ]] || { echo "只支持 Ubuntu 和 macOS"; exit 1; }
  R=https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME
  curl -fsSL --retry 3 "$R.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL --retry 3 "$R.tailscale-keyring.list" -o /etc/apt/sources.list.d/tailscale.list
  chmod 644 /usr/share/keyrings/tailscale-archive-keyring.gpg /etc/apt/sources.list.d/tailscale.list
  apt-get update -q -o Dir::Etc::sourcelist=sources.list.d/tailscale.list -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0
  apt-get install -y -q tailscale
  systemctl enable --now tailscaled
fi

for _ in {1..30}; do
  STATE=$(tailscale status --json 2>/dev/null | grep -o '"BackendState": *"[A-Za-z]*"' || true)
  [[ $STATE == *Running* || $STATE == *NeedsLogin* || $STATE == *Stopped* ]] && break
  sleep 0.5
done
echo "用浏览器打开下面的网址登录（已登录过就不会出现）："
tailscale up --accept-dns=false --accept-routes=false
check
