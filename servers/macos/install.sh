#!/usr/bin/env bash
# 在 Mac 上安装 / 更新通信服务：Synapse（SQLite）+ LiveKit + rtc-auth + HTTPS 入口（Caddy），由 launchd 开机自启。
#   ./install.sh            安装或更新并重启（可重复执行，已有的密钥、账号、聊天记录不变）
#   ./install.sh uninstall  停止并移除（数据保留）
# 先用 scripts/tls-mac.sh（在有根证书签名密钥的机器上）放好 tls/server.crt 和 tls/server.key。
set -euo pipefail
cd "$(dirname "$0")"
DIR=$(pwd) LA=~/Library/LaunchAgents LOGS=~/Library/Logs/synneu
SERVICES=(synapse livekit rtc-auth https)
rand() { openssl rand -base64 96 | tr -dc 'A-Za-z0-9' | cut -c "1-$1"; }
stop() {
  launchctl bootout "gui/$(id -u)/io.synneu.$1" 2>/dev/null || true
  for _ in $(seq 60); do launchctl print "gui/$(id -u)/io.synneu.$1" >/dev/null 2>&1 || return 0; sleep 0.5; done
}
[[ $(uname) == Darwin ]] || { echo "只能在 macOS 上运行"; exit 1; }
if [[ ${1:-} == uninstall ]]; then
  for s in "${SERVICES[@]}"; do stop "$s"; rm -f "$LA/io.synneu.$s.plist"; done
  echo "✔ 已卸载（data/ 和 .env 保留）"; exit 0
fi
umask 077
[[ -f tls/server.crt && -f tls/server.key ]] || { echo "✘ 缺少 tls/server.crt、tls/server.key"; exit 1; }
for t in synapse livekit caddy rtc-auth; do ./build.sh $t; done

# ── 密钥和配置 ──
touch .env
add() { grep -q "^$1=" .env || echo "$1=$2" >> .env; }
add SERVER_NAME synneu.io
add LAN_IP "$(ipconfig getifaddr en0 || ipconfig getifaddr en1)"
add REGISTRATION_SECRET "$(rand 40)"
add MACAROON_SECRET "$(rand 40)"
add FORM_SECRET "$(rand 40)"
add LIVEKIT_API_KEY synneu-mac
add LIVEKIT_API_SECRET "$(rand 48)"
add TEST_USER test
add TEST_PASSWORD "$(rand 40 | tr 'A-Z' 'a-z' | tr -d '01lo' | cut -c 1-12)"
add MAC_BOT_USER mac
add MAC_BOT_PASSWORD "$(rand 24)"
add CLAUDE_BOT_USER claude-code
add CLAUDE_BOT_PASSWORD "$(rand 24)"
# 装了 Tailscale 就同时用它的地址，在外面也能通话；没连上时沿用 .env 里记下的
TS=$(/usr/local/bin/tailscale ip -4 2>/dev/null | head -1 || true)
[[ -z $TS ]] || { grep -v '^TAILSCALE_IP=' .env > .env.new; echo "TAILSCALE_IP=$TS" >> .env.new; mv .env.new .env; }
set -a; source ./.env; set +a
mkdir -p data/media "$LA" "$LOGS"
[[ -f data/signing.key ]] || synapse-venv/bin/generate_signing_key -o data/signing.key
cat > data/log.yaml <<EOF
version: 1
formatters: {f: {format: '%(asctime)s %(levelname)s %(name)s %(message)s'}}
handlers: {console: {class: logging.StreamHandler, formatter: f}}
root: {level: WARNING, handlers: [console]}
disable_existing_loggers: false
EOF
cat > data/homeserver.yaml <<EOF
# 由 install.sh 生成，改动会被覆盖。私有网络：关闭联邦、关闭开放注册。
server_name: "$SERVER_NAME"
public_baseurl: "https://$LAN_IP:50010/"
pid_file: "$DIR/data/homeserver.pid"
report_stats: false
listeners:
  - port: 50000
    type: http
    tls: false
    x_forwarded: true
    bind_addresses: ["127.0.0.1"]
    resources: [{names: [client], compress: false}]
database:
  name: sqlite3
  args: {database: "$DIR/data/homeserver.db"}
log_config: "$DIR/data/log.yaml"
media_store_path: "$DIR/data/media"
signing_key_path: "$DIR/data/signing.key"
macaroon_secret_key: "$MACAROON_SECRET"
form_secret: "$FORM_SECRET"
registration_shared_secret: "$REGISTRATION_SECRET"
enable_registration: false
federation_domain_whitelist: []
trusted_key_servers: []
suppress_key_server_warning: true
allow_public_rooms_without_auth: false
allow_public_rooms_over_federation: false
rc_message: {per_second: 10, burst_count: 50}
rc_login:
  address: {per_second: 1, burst_count: 20}
  account: {per_second: 1, burst_count: 20}
  failed_attempts: {per_second: 0.5, burst_count: 10}
max_upload_size: 100M
url_preview_enabled: false
encryption_enabled_by_default_for_room_type: "off"
EOF
cat > data/livekit.yaml <<EOF
# 由 install.sh 生成，改动会被覆盖
port: 50002
bind_addresses: ["127.0.0.1"]
rtc:
  tcp_port: 0             # 只用 UDP：ICE-TCP 会同时监听公网 IPv6
  port_range_start: 50020
  port_range_end: 50100
  use_external_ip: false
  node_ip: $LAN_IP
  advertise_internal_ip: true  # 否则所有地址都被改写成 node_ip，Tailscale 上通话接不通
  ips: {includes: [$LAN_IP/32${TAILSCALE_IP:+, $TAILSCALE_IP/32}]}
  stun_servers: []
keys: {"$LIVEKIT_API_KEY": "$LIVEKIT_API_SECRET"}
room: {empty_timeout: 300, departure_timeout: 200}
logging: {level: info}
EOF

# ── launchd（密钥只从 .env 读，不写进 plist）──
service() { # 名称 命令
  local l=io.synneu.$1
  cat > "$LA/$l.plist" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$l</string>
  <key>ProgramArguments</key><array><string>/bin/zsh</string><string>-c</string><string>$2</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>10</integer>
  <key>ExitTimeOut</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOGS/$l.log</string><key>StandardErrorPath</key><string>$LOGS/$l.log</string>
</dict></plist>
XML
  stop "$1"
  launchctl bootstrap "gui/$(id -u)" "$LA/$l.plist"
}
up() { for _ in $(seq 60); do curl -fsS -m 2 "$1" >/dev/null 2>&1 && { echo "✔ $2"; return 0; }; sleep 0.5; done; echo "✘ $2 没有启动，看 $LOGS"; exit 1; }
service synapse 'exec synapse-venv/bin/python -m synapse.app.homeserver -c data/homeserver.yaml'
# LiveKit 只在启动时读一次网卡。开机时它比网络先起来就会一直接不通电话，所以等地址都有了再启动（最多 90 秒）
service livekit "for i in {1..90}; do a=\$(ifconfig); [[ \$a == *'inet $LAN_IP '* ]] ${TAILSCALE_IP:+&amp;&amp; [[ \$a == *'inet $TAILSCALE_IP '* ]]} &amp;&amp; break; sleep 1; done
exec bin/livekit-server --config data/livekit.yaml"
service rtc-auth 'set -a; source ./.env; set +a; unset TEST_PASSWORD MAC_BOT_PASSWORD CLAUDE_BOT_PASSWORD REGISTRATION_SECRET MACAROON_SECRET FORM_SECRET
export HOMESERVER_URL=http://127.0.0.1:50000 LIVEKIT_PUBLIC_URL=wss://$LAN_IP:50012 LIVEKIT_PORT=50002 LIVEKIT_TLS_PORT=50012
export DIRECTORY_DB="sqlite:$PWD/data/homeserver.db" VOICE_AGENTS="mac-ai=@$MAC_BOT_USER:$SERVER_NAME,claude-code-ai=@$CLAUDE_BOT_USER:$SERVER_NAME"
cd rtc-auth; exec .venv/bin/uvicorn app:app --host 127.0.0.1 --port 50001'
service https 'exec bin/caddy run --config Caddyfile --adapter caddyfile'
up http://127.0.0.1:50000/health Synapse
up http://127.0.0.1:50002/ LiveKit
up http://127.0.0.1:50001/health rtc-auth

# ── 账号（已有的不变）──
register() {
  local out
  if out=$(synapse-venv/bin/register_new_matrix_user -u "$1" -p "$2" --no-admin -c data/homeserver.yaml http://127.0.0.1:50000 2>&1); then echo "✔ 新建账号 @$1:$SERVER_NAME"
  elif [[ $out == *"already taken"* ]]; then echo "· @$1:$SERVER_NAME 已存在"
  else echo "✘ @$1：$out"; exit 1; fi
}
register "$TEST_USER" "$TEST_PASSWORD"
register "$MAC_BOT_USER" "$MAC_BOT_PASSWORD"
register "$CLAUDE_BOT_USER" "$CLAUDE_BOT_PASSWORD"
echo "✔ App 里填：https://$LAN_IP:50010 和 https://$LAN_IP:50011，用户名 ${TEST_USER}，密码在 ${DIR}/.env 的 TEST_PASSWORD"
if [[ -n ${TAILSCALE_IP:-} ]]; then
  echo "  在外面（手机要打开 Tailscale）填：https://$TAILSCALE_IP:50010 和 https://$TAILSCALE_IP:50011"
  openssl x509 -in tls/server.crt -noout -text | grep -qF "IP Address:$TAILSCALE_IP" || echo "✘ 证书里没有 ${TAILSCALE_IP}，用 scripts/tls-mac.sh 重新签发"
fi
