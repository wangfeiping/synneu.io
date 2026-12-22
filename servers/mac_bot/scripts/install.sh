#!/usr/bin/env bash
# 在 Mac mini 上安装 mac_bot：Python 虚拟环境 + 依赖 + launchd 开机自启（文字 bot、语音 agent 两个服务）
#   ./scripts/install.sh            安装/更新并启动
#   ./scripts/install.sh uninstall  停止并移除 launchd 服务
set -euo pipefail
cd "$(dirname "$0")/.."
DIR=$(pwd)
LA=~/Library/LaunchAgents
LOGS=~/Library/Logs/synneu
SERVICES=(io.synneu.macbot.display io.synneu.macbot.text io.synneu.macbot.voice io.synneu.zeroclaw io.synneu.claude-cli)
ZC_BIN=${ZEROCLAW_BIN:-$HOME/.local/bin/zeroclaw}

if [[ ${1:-} == uninstall ]]; then
  for s in "${SERVICES[@]}"; do
    launchctl bootout "gui/$(id -u)/$s" 2>/dev/null || true
    rm -f "$LA/$s.plist"
  done
  echo "✔ 已卸载 launchd 服务（代码和 .env 保留）"; exit 0
fi

[[ $(uname) == Darwin ]] || { echo "只能在 macOS 上运行"; exit 1; }
[[ -f .env ]] || { cp .env.example .env; echo "已生成 .env，请先填写其中的密码/令牌，再重新运行本脚本"; exit 1; }
grep -qE '^(MATRIX_PASSWORD|GATEWAY_TOKEN|LIVEKIT_API_SECRET)=$' .env && { echo "✘ .env 里还有必填项为空"; exit 1; }

if ! command -v uv >/dev/null; then
  echo "▶ 安装 uv（Python 环境管理）"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
echo "▶ 创建虚拟环境并安装依赖"
uv venv -q --allow-existing -p 3.12 .venv   # 重复运行（更新）时沿用已有环境
VIRTUAL_ENV=$DIR/.venv uv pip install -q -r requirements.txt
.venv/bin/python voice_agent.py download-files >/dev/null 2>&1 || true

echo "▶ 检查服务器连通性"
set -a; source .env; set +a
curl -fsS -m 5 "${HOMESERVER_URL}/health" >/dev/null && echo "  ✔ Matrix" || echo "  ✘ Matrix 连不上 ${HOMESERVER_URL}"
code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${GATEWAY_TOKEN}" "${GATEWAY_URL}/models")
[[ $code == 200 ]] && echo "  ✔ 模型网关" || echo "  ✘ 模型网关返回 $code（检查 GATEWAY_URL / GATEWAY_TOKEN）"

mkdir -p "$LA" "$LOGS"
write_plist() { # label args...（工作目录默认是 mac_bot，可用 WD=... 覆盖）
  local label=$1; shift
  local wd=${WD:-$DIR}
  local args=""; for a in "$@"; do args+="<string>$a</string>"; done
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
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  # bootout 是异步的：等旧进程完全退出再注册，否则 bootstrap 报 “5: Input/output error”
  for _ in $(seq 80); do launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 || break; sleep 0.5; done
  launchctl bootstrap "gui/$(id -u)" "$LA/$label.plist"
}
if [[ ${BRAIN:-local} == zeroclaw ]]; then
  # ZeroClaw 守护进程：网关只监听 127.0.0.1:42617，文字和语音两个服务通过 ws://…/acp 共用它（见 zc_bridge.py）
  [[ -x $ZC_BIN ]] || { echo "✘ 没有找到 $ZC_BIN（见 README“ZeroClaw”安装步骤）"; exit 1; }
  echo "▶ 启动 ZeroClaw 守护进程"
  : > "$LOGS/io.synneu.zeroclaw.log"
  WD=$HOME write_plist io.synneu.zeroclaw "$ZC_BIN" daemon
  for _ in $(seq 30); do curl -fsS -m 2 http://127.0.0.1:42617/health >/dev/null 2>&1 && break; sleep 1; done
  if [[ -z ${ZEROCLAW_TOKEN:-} ]]; then
    # 首次运行：用守护进程打印的一次性配对码换取令牌，直接写进 .env（令牌不显示在屏幕上）
    code=$(grep -o 'X-Pairing-Code: [A-Za-z0-9_-]*' "$LOGS/io.synneu.zeroclaw.log" | head -1 | cut -d' ' -f2)
    tok=$(curl -s -m 10 -X POST http://127.0.0.1:42617/pair -H "X-Pairing-Code: $code" \
          | .venv/bin/python -c 'import sys,json; print(json.load(sys.stdin).get("token", ""))' 2>/dev/null || true)
    [[ -n $tok ]] || { echo "✘ ZeroClaw 配对失败（看 $LOGS/io.synneu.zeroclaw.log）"; exit 1; }
    sed -i '' '/^ZEROCLAW_TOKEN=/d' .env
    grep -q '^ZEROCLAW_URL=' .env || echo 'ZEROCLAW_URL=ws://127.0.0.1:42617/acp' >> .env
    echo "ZEROCLAW_TOKEN=$tok" >> .env
    echo "  ✔ 已与 ZeroClaw 配对"
  fi
else
  launchctl bootout "gui/$(id -u)/io.synneu.zeroclaw" 2>/dev/null || true
fi
if [[ -x $HOME/.local/bin/claude ]] || command -v claude >/dev/null; then
  # 在 tmux 里运行的 Claude Code：需要确认 / 提问 / 完成时通知到聊天（见 claude_bridge.py）
  .venv/bin/python claude_hook.py install | sed 's/^/  /'
fi
if [[ ${CLAUDE_CLI_AUTOSTART:-0} == 1 ]]; then
  # 开机后保持一个运行 claude（开启 Remote Control）的 tmux 会话（见 scripts/claude_cli_keeper.sh）
  write_plist io.synneu.claude-cli /bin/zsh "$DIR/scripts/claude_cli_keeper.sh"
else
  launchctl bootout "gui/$(id -u)/io.synneu.claude-cli" 2>/dev/null || true
fi
# 显示器：物理显示器优先；没有时创建虚拟显示器，并保证目标显示器是主显示器（见 display.py）
write_plist io.synneu.macbot.display "$DIR/.venv/bin/python" "$DIR/display.py"
write_plist io.synneu.macbot.text  "$DIR/.venv/bin/python" "$DIR/matrix_bot.py"
write_plist io.synneu.macbot.voice "$DIR/.venv/bin/python" "$DIR/voice_agent.py" start

echo "✔ 已启动。日志：tail -f $LOGS/*.log"
echo "  首次运行时 macOS 会请求权限（见 README“macOS 权限”）。"
