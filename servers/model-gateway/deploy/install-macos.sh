#!/usr/bin/env bash
# 在 Mac 上安装 / 更新模型网关（只用 Gemini API，配置见 config.gemini.yaml），由 launchd 开机自启，只监听 127.0.0.1:50004
#   ./deploy/install-macos.sh            安装或更新并重启
#   ./deploy/install-macos.sh uninstall  停止并移除（代码、.env、用量记录保留）
# .env 里要有 GEMINI_API_KEY；GATEWAY_TOKEN（bot 和 ZeroClaw 用它访问网关）没有时自动生成。
set -euo pipefail
cd "$(dirname "$0")/.."
DIR=$(pwd) LABEL=io.synneu.model-gateway PORT=${PORT:-50004}
PLIST=~/Library/LaunchAgents/$LABEL.plist LOG=~/Library/Logs/synneu/$LABEL.log
export PATH="$HOME/.local/bin:$PATH"

stop() {
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  for _ in $(seq 40); do launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || return 0; sleep 0.5; done
}
[[ $(uname) == Darwin ]] || { echo "只能在 macOS 上运行"; exit 1; }
if [[ ${1:-} == uninstall ]]; then stop; rm -f "$PLIST"; echo "✔ 已卸载"; exit 0; fi

umask 077
grep -qs '^GEMINI_API_KEY=.' .env || { echo "✘ $DIR/.env 里没有 GEMINI_API_KEY"; exit 1; }
grep -q '^GATEWAY_TOKEN=.' .env || echo "GATEWAY_TOKEN=$(openssl rand -hex 24)" >> .env
uv venv -q --allow-existing -p 3.12 .venv
VIRTUAL_ENV=$DIR/.venv uv pip install -q -r requirements.txt
mkdir -p state "$(dirname "$PLIST")" "$(dirname "$LOG")"
# 密钥只从 .env 读，不写进 plist
cat > "$PLIST" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/zsh</string><string>-c</string>
    <string>set -a; source ./.env; set +a; exec .venv/bin/python -u app.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict>
    <key>GATEWAY_CONFIG</key><string>$DIR/config.gemini.yaml</string>
    <key>STATE_DIR</key><string>$DIR/state</string>
    <key>PORT</key><string>$PORT</string>
  </dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG</string><key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
XML
stop
launchctl bootstrap "gui/$(id -u)" "$PLIST"
for _ in $(seq 30); do curl -fsS -m 2 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && { echo "✔ 模型网关已启动：http://127.0.0.1:$PORT/v1"; exit 0; }; sleep 0.5; done
echo "✘ 没有启动，看 $LOG"; exit 1
