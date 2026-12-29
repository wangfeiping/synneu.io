#!/usr/bin/env bash
# 首次部署初始化（可重复执行：已存在的密钥和配置不会被覆盖）
#   1. 生成 .env（随机密码/密钥）
#   2. 生成 Synapse 配置（签名密钥 + homeserver.yaml）
#   3. 生成 LiveKit、Element Web 配置
#   4. 检查语音模型
set -euo pipefail
cd "$(dirname "$0")/.."

SYNAPSE_IMAGE=matrixdotorg/synapse:v1.167.1
rand() { head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c "${1:-32}"; }

# ── 1. .env ─────────────────────────────────────────────────────────
if [[ ! -f .env ]]; then
  echo "▶ 生成 .env"
  host_ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')
  host_ip=${PUBLIC_HOST:-$host_ip}
  [[ -n $host_ip ]] || { echo "✘ 找不到本机的局域网地址，用 PUBLIC_HOST=<地址> ./scripts/init.sh 指定" >&2; exit 1; }
  sed -e "s/^PUBLIC_HOST=.*/PUBLIC_HOST=$host_ip/" \
      -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(rand)/" \
      -e "s/^SYNAPSE_REGISTRATION_SECRET=.*/SYNAPSE_REGISTRATION_SECRET=$(rand 40)/" \
      -e "s/^LIVEKIT_API_SECRET=.*/LIVEKIT_API_SECRET=$(rand 48)/" \
      -e "s/^QWEN_BOT_PASSWORD=.*/QWEN_BOT_PASSWORD=$(rand 24)/" \
      -e "s/^CLAUDE_BOT_PASSWORD=.*/CLAUDE_BOT_PASSWORD=$(rand 24)/" \
      -e "s/^VOICE_BOT_PASSWORD=.*/VOICE_BOT_PASSWORD=$(rand 24)/" \
      -e "s/^MAC_BOT_PASSWORD=.*/MAC_BOT_PASSWORD=$(rand 24)/" \
      -e "s/^UBUNTU_BOT_PASSWORD=.*/UBUNTU_BOT_PASSWORD=$(rand 24)/" \
      -e "s/^CLAUDE_CODE_BOT_PASSWORD=.*/CLAUDE_CODE_BOT_PASSWORD=$(rand 24)/" \
      -e "s/^TEST_PASSWORD=.*/TEST_PASSWORD=$(rand 12)/" \
      -e "s/^SERVER_IDENTITY_KEY=.*/SERVER_IDENTITY_KEY=$(rand 40)/" \
      -e "s/^DIRECTORY_DB_PASSWORD=.*/DIRECTORY_DB_PASSWORD=$(rand)/" \
      -e "s/^MODEL_GATEWAY_TOKEN=.*/MODEL_GATEWAY_TOKEN=$(rand 40)/" \
      $(for n in QWEN CLAUDE VOICE DUPLEX UBUNTU PERSONAL; do echo "-e s/^GATEWAY_TOKEN_$n=.*/GATEWAY_TOKEN_$n=$(rand 40)/"; done) \
      .env.example > .env
  chmod 600 .env
fi
# 旧版 .env 升级：补上后来新增的变量
add_var() { grep -q "^$1=" .env || { echo "▶ .env 新增 $1"; echo "$1=$2" >> .env; }; }
add_var SYNNEU_SERVER_HOST ""
ts_ip=$(tailscale ip -4 2>/dev/null | head -1 || true)
add_var TAILSCALE_HOST "$ts_ip"
[[ -z $ts_ip ]] || sed -i "s/^TAILSCALE_HOST=$/TAILSCALE_HOST=$ts_ip/" .env   # 先部署、后装 Tailscale 的情况
add_var TEST_FEATURES false
add_var MAC_BOT_USER mac
add_var MAC_BOT_PASSWORD "$(rand 24)"
add_var UBUNTU_BOT_USER ubuntu
add_var UBUNTU_BOT_PASSWORD "$(rand 24)"
add_var CLAUDE_CODE_BOT_USER claude-code
add_var CLAUDE_CODE_BOT_PASSWORD "$(rand 24)"
add_var MODEL_GATEWAY_TOKEN "$(rand 40)"
for n in QWEN CLAUDE VOICE DUPLEX UBUNTU PERSONAL; do add_var GATEWAY_TOKEN_$n "$(rand 40)"; done
add_var CLAUDE_TOKENS_PER_DAY 500000
add_var TEST_USER test
add_var SERVER_IDENTITY_KEY "$(rand 40)"
add_var TEST_PASSWORD "$(rand 12)"
add_var DIRECTORY_DB_PASSWORD "$(rand)"

set -a; source .env; set +a
mkdir -p data/synapse data/postgres data/models data/qwen-bot data/claude-bot data/voice-agent data/duplex-agent data/model-gateway

# ── 2. Synapse ───────────────────────────────────────────────────────
if [[ ! -f data/synapse/homeserver.yaml ]]; then
  echo "▶ 生成 Synapse 签名密钥和配置（server_name=${SERVER_NAME}）"
  docker run --rm -v "$PWD/data/synapse:/data" \
    -e SYNAPSE_SERVER_NAME="$SERVER_NAME" -e SYNAPSE_REPORT_STATS=no \
    -e UID="$(id -u)" -e GID="$(id -g)" \
    "$SYNAPSE_IMAGE" generate >/dev/null
  macaroon=$(awk '/^macaroon_secret_key:/{print $2}' data/synapse/homeserver.yaml | tr -d '"')
  form=$(awk '/^form_secret:/{print $2}' data/synapse/homeserver.yaml | tr -d '"')
  cat > data/synapse/homeserver.yaml <<EOF
# 由 scripts/init.sh 生成。私有网络：关闭联邦、关闭开放注册。
server_name: "${SERVER_NAME}"
public_baseurl: "http://${PUBLIC_HOST}:50000/"
pid_file: /data/homeserver.pid
report_stats: false

listeners:
  - port: 8008
    type: http
    tls: false
    x_forwarded: true
    bind_addresses: ["0.0.0.0"]
    resources:
      - names: [client]       # 不开放 federation 资源
        compress: false

database:
  name: psycopg2
  args:
    user: synapse
    password: "${POSTGRES_PASSWORD}"
    database: synapse
    host: postgres
    cp_min: 5
    cp_max: 10

log_config: "/data/${SERVER_NAME}.log.config"
media_store_path: /data/media_store
signing_key_path: "/data/${SERVER_NAME}.signing.key"
macaroon_secret_key: "${macaroon}"
form_secret: "${form}"
registration_shared_secret: "${SYNAPSE_REGISTRATION_SECRET}"

# 私有网络
enable_registration: false
federation_domain_whitelist: []
trusted_key_servers: []
suppress_key_server_warning: true
allow_public_rooms_without_auth: false
allow_public_rooms_over_federation: false

# 文字 AI 用“编辑消息”实现流式输出，消息频率较高
rc_message:
  per_second: 10
  burst_count: 50
# 私有网络、设备少：放宽登录限流（默认值容易被 bot 启动重试触发）
rc_login:
  address: { per_second: 1, burst_count: 20 }
  account: { per_second: 1, burst_count: 20 }
  failed_attempts: { per_second: 0.5, burst_count: 10 }

max_upload_size: 100M
url_preview_enabled: false

# 新建私聊默认不开 E2EE（第一阶段 bot 与 App 不处理加密，链路靠局域网/VPN；见 README）
encryption_enabled_by_default_for_room_type: "off"
EOF
fi

# ── 3. LiveKit / Element ──────────────────────────────────────────────
if [[ ! -f livekit/livekit.yaml ]]; then
  echo "▶ 生成 livekit/livekit.yaml"
  cat > livekit/livekit.yaml <<EOF
# 由 scripts/init.sh 生成
port: 50002
bind_addresses: ["0.0.0.0"]
rtc:
  tcp_port: 50003   # ICE/TCP 备用通道（UDP 不通时用），放在对外统一的 50000–50100 段
  port_range_start: 50000
  port_range_end: 50100
  use_external_ip: false
  node_ip: ${PUBLIC_HOST}
  advertise_internal_ip: true       # 否则所有 IPv4 都被改写成 node_ip，走 Tailscale 时通话接不通
  ips: {excludes: ["172.16.0.0/12"]}   # 不公布 Docker 网桥的地址
keys:
  ${LIVEKIT_API_KEY}: ${LIVEKIT_API_SECRET}
room:
  empty_timeout: 300
  departure_timeout: 200  # 通话中掉线后给对方留的重连时间
logging:
  level: info
EOF
fi

if [[ ! -f element/config.json ]]; then
  cat > element/config.json <<EOF
{
  "default_server_config": {
    "m.homeserver": { "base_url": "http://${PUBLIC_HOST}:50000", "server_name": "${SERVER_NAME}" }
  },
  "disable_custom_urls": false,
  "disable_guests": true,
  "brand": "Synneu"
}
EOF
fi

# ── HTTPS 证书 ────────────────────────────────────────────────────────
./scripts/tls.sh

# ── 4. 语音模型 ────────────────────────────────────────────────────
R=https://github.com/k2-fsa/sherpa-onnx/releases/download
fetch_model() { # 目录名 下载路径
  if [[ ! -d "data/models/$1" ]]; then
    echo "▶ 下载模型 $1"
    curl -fSL "$R/$2" | tar xj -C data/models
  fi
}
fetch_model sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09 \
  asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2
fetch_model kokoro-multi-lang-v1_1 tts-models/kokoro-multi-lang-v1_1.tar.bz2

echo "✔ 初始化完成。下一步：docker compose up -d --build && ./scripts/create-users.sh"
