#!/usr/bin/env bash
# 在 Mac 上安装 / 更新 bot（配置 mac）：Python 虚拟环境 + 依赖 + launchd 开机自启（显示器、文字、语音三个服务）
#   ./deploy/install-macos.sh            安装或更新，并重启这三个服务
#   ./deploy/install-macos.sh uninstall  停止并移除 launchd 服务
# ZeroClaw 守护进程只在配置变化时重启；正在运行的 Claude Code 会话不会被打断（新配置下次登录时生效）。
set -euo pipefail
cd "$(dirname "$0")/.."
DIR=$(pwd)
LA=~/Library/LaunchAgents
LOGS=~/Library/Logs/synneu
SERVICES=(io.synneu.macbot.display io.synneu.macbot.text io.synneu.macbot.voice io.synneu.claudebot.text io.synneu.claudebot.voice io.synneu.mouse io.synneu.zeroclaw io.synneu.claude-cli)
ZC_BIN=${ZEROCLAW_BIN:-$HOME/.local/bin/zeroclaw}

if [[ ${1:-} == uninstall ]]; then
  for s in "${SERVICES[@]}"; do
    launchctl bootout "gui/$(id -u)/$s" 2>/dev/null || true
    rm -f "$LA/$s.plist"
  done
  echo "✔ 已卸载 launchd 服务（代码和 .env 保留）"; exit 0
fi

[[ $(uname) == Darwin ]] || { echo "只能在 macOS 上运行"; exit 1; }
[[ -f .env ]] || { cp deploy/mac.env.example .env; chmod 600 .env; echo "已生成 .env，请先填写其中的密码/令牌，再重新运行本脚本"; exit 1; }
grep -qE '^(MATRIX_PASSWORD|GATEWAY_TOKEN|LIVEKIT_API_SECRET)=$' .env && { echo "✘ .env 里还有必填项为空"; exit 1; }

grep -q '^BOT_PROFILE=' .env || echo 'BOT_PROFILE=mac' >> .env

if ! command -v uv >/dev/null; then
  echo "▶ 安装 uv（Python 环境管理）"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
echo "▶ 创建虚拟环境并安装依赖"
uv venv -q --allow-existing -p 3.12 .venv   # 重复运行（更新）时沿用已有环境
VIRTUAL_ENV=$DIR/.venv uv pip install -q -r requirements-operator.txt
.venv/bin/python -m voice.agent download-files >/dev/null 2>&1 || true

echo "▶ 检查服务器连通性"
set -a; source .env; set +a
curl -fsS -m 5 "${HOMESERVER_URL}/health" >/dev/null && echo "  ✔ Matrix" || echo "  ✘ Matrix 连不上 ${HOMESERVER_URL}"
code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${GATEWAY_TOKEN}" "${GATEWAY_URL}/models" || true)   # 连不上时是 000，不能让 set -e 中止安装
[[ $code == 200 ]] && echo "  ✔ 模型网关" || echo "  ✘ 模型网关返回 $code（检查 GATEWAY_URL / GATEWAY_TOKEN）"

mkdir -p "$LA" "$LOGS"
stop_service() { # label：停止并等它完全退出。bootout 是异步的，没退完就注册会报 “5: Input/output error”，或被误判为还在运行
  launchctl bootout "gui/$(id -u)/$1" 2>/dev/null || true
  for _ in $(seq 80); do launchctl print "gui/$(id -u)/$1" >/dev/null 2>&1 || return 0; sleep 0.5; done
  echo "✘ $1 没有在 40 秒内退出"; return 1
}
write_plist() { # label args...（工作目录默认是 bot 目录，可用 WD=... 覆盖；KEEP=1：配置没变且正在运行时不重启；KEEP=2：正在运行就不重启）
  local label=$1; shift
  local wd=${WD:-$DIR}
  local args=""; for a in "$@"; do args+="<string>$a</string>"; done
  local old; old=$(cat "$LA/$label.plist" 2>/dev/null || true)
  cat > "$LA/$label.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>$args</array>
  <key>WorkingDirectory</key><string>$wd</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ExitTimeOut</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOGS/$label.log</string>
  <key>StandardErrorPath</key><string>$LOGS/$label.log</string>
</dict></plist>
PLIST
  if launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
    [[ ${KEEP:-0} == 2 || ( ${KEEP:-0} == 1 && $old == "$(cat "$LA/$label.plist")" ) ]] && { echo "  $label 正在运行，不重启"; return 0; }
  fi
  stop_service "$label"
  launchctl bootstrap "gui/$(id -u)" "$LA/$label.plist"
}
if [[ ${BRAIN:-local} == zeroclaw ]]; then
  # ZeroClaw 守护进程：网关只监听 127.0.0.1:42617，文字和语音两个服务通过 ws://…/acp 共用它（见 agents/zeroclaw.py）
  [[ -x $ZC_BIN ]] || { echo "✘ 没有找到 $ZC_BIN（见 README“ZeroClaw”安装步骤）"; exit 1; }
  echo "▶ 启动 ZeroClaw 守护进程"
  # 鼠标和截图工具由文字 bot 经本机 MCP 提供给它（见 agents/desktop_mcp.py）
  if [[ -z ${DESKTOP_MCP_TOKEN:-} ]]; then
    DESKTOP_MCP_TOKEN=$(openssl rand -hex 32)
    echo "DESKTOP_MCP_TOKEN=$DESKTOP_MCP_TOKEN" >> .env
  fi
  zc_changed=$(DESKTOP_MCP_TOKEN=$DESKTOP_MCP_TOKEN .venv/bin/python deploy/zeroclaw_desktop.py "${ZEROCLAW_AGENT:-mac}")
  [[ $zc_changed != changed ]] || { echo "  已给 ZeroClaw 加上鼠标和截图工具"; stop_service io.synneu.zeroclaw; }
  [[ -n ${ZEROCLAW_TOKEN:-} ]] || : > "$LOGS/io.synneu.zeroclaw.log"
  WD=$HOME KEEP=1 write_plist io.synneu.zeroclaw "$ZC_BIN" daemon
  zc_ws=${ZEROCLAW_URL:-ws://127.0.0.1:42617/acp}
  zc_http=${zc_ws/#ws/http}; zc_http=${zc_http%/acp}
  for _ in $(seq 30); do curl -fsS -m 2 "$zc_http/health" >/dev/null 2>&1 && break; sleep 1; done
  if [[ -z ${ZEROCLAW_TOKEN:-} ]]; then
    # 首次运行：用守护进程打印的一次性配对码换取令牌，直接写进 .env（令牌不显示在屏幕上）
    code=$(grep -o 'X-Pairing-Code: [A-Za-z0-9_-]*' "$LOGS/io.synneu.zeroclaw.log" | head -1 | cut -d' ' -f2)
    tok=$(curl -s -m 10 -X POST "$zc_http/pair" -H "X-Pairing-Code: $code" \
          | .venv/bin/python -c 'import sys,json; print(json.load(sys.stdin).get("token", ""))' 2>/dev/null || true)
    [[ -n $tok ]] || { echo "✘ ZeroClaw 配对失败（看 $LOGS/io.synneu.zeroclaw.log）"; exit 1; }
    sed -i '' '/^ZEROCLAW_TOKEN=/d' .env
    grep -q '^ZEROCLAW_URL=' .env || echo "ZEROCLAW_URL=$zc_ws" >> .env
    echo "ZEROCLAW_TOKEN=$tok" >> .env
    echo "  ✔ 已与 ZeroClaw 配对"
  fi
else
  launchctl bootout "gui/$(id -u)/io.synneu.zeroclaw" 2>/dev/null || true
fi
if [[ -x $HOME/.local/bin/claude ]] || command -v claude >/dev/null; then
  # 在 tmux 里运行的 Claude Code：需要确认 / 提问 / 完成时通知到聊天（见 agents/claude_code.py）
  .venv/bin/python agents/claude_hook.py install | sed 's/^/  /'
fi
if [[ ${CLAUDE_CLI_AUTOSTART:-0} == 1 ]]; then
  # 开机后保持一个运行 claude（开启 Remote Control）的 tmux 会话（见 scripts/claude_cli_keeper.sh）
  KEEP=2 write_plist io.synneu.claude-cli /bin/zsh "$DIR/scripts/claude_cli_keeper.sh"
else
  launchctl bootout "gui/$(id -u)/io.synneu.claude-cli" 2>/dev/null || true
fi
# 显示器：物理显示器优先；没有时创建虚拟显示器，并保证目标显示器是主显示器（见 tools/display.py）
write_plist io.synneu.macbot.display "$DIR/.venv/bin/python" -m tools.display
# 鼠标：单独的小 App，只有它有控制 Mac 的权限（见 deploy/mouse/mouse.c）
before=$(cat "$HOME/Applications/Synneu Mouse.app/Contents/Resources/source" 2>/dev/null || true)
bash deploy/mouse/build.sh
if [[ -x "$HOME/Applications/Synneu Mouse.app/Contents/MacOS/mouse" ]]; then
  mkdir -p state
  keep=1; [[ $before == "$(cat "$HOME/Applications/Synneu Mouse.app/Contents/Resources/source")" ]] || keep=0
  KEEP=$keep write_plist io.synneu.mouse "$HOME/Applications/Synneu Mouse.app/Contents/MacOS/mouse" "$DIR/state/mouse.sock"
fi
write_plist io.synneu.macbot.text  "$DIR/.venv/bin/python" "$DIR/main.py"
write_plist io.synneu.macbot.voice "$DIR/.venv/bin/python" -m voice.agent start
# @claude-code：直接和常驻的 claude 会话对话（见 deploy/macos.md）
if [[ -f .env.claude-code ]]; then
  write_plist io.synneu.claudebot.text  /usr/bin/env BOT_PROFILE=claude-code "$DIR/.venv/bin/python" "$DIR/main.py"
  write_plist io.synneu.claudebot.voice /usr/bin/env BOT_PROFILE=claude-code "$DIR/.venv/bin/python" -m voice.agent start
fi

echo "✔ 已启动。日志：tail -f $LOGS/*.log"
echo "  首次运行时 macOS 会请求权限（见 README“macOS 权限”）。"
