#!/usr/bin/env bash
# 创建账号：.env 的 TEST_USER（普通用户）+ AI 账号（qwen / claude / voice / mac / ubuntu / claude-code）。
# 可重复执行。
#   ./scripts/create-users.sh                 # 按 .env 创建
#   ./scripts/create-users.sh <用户名> [密码]   # 另外再建一个普通账号
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a

me=${1:-}
my_pass=${2:-}

register() { # user password admin(yes/no)
  local flag=--no-admin; [[ $3 == yes ]] && flag=--admin
  if out=$(docker compose exec -T synapse register_new_matrix_user \
      -u "$1" -p "$2" $flag -k "$SYNAPSE_REGISTRATION_SECRET" http://localhost:8008 2>&1); then
    echo "  ✔ @$1:$SERVER_NAME"
  elif grep -q "User ID already taken" <<<"$out"; then
    echo "  · @$1:$SERVER_NAME 已存在"
  else
    echo "  ✘ @$1: $out"; return 1
  fi
}

echo "▶ 等待 Synapse 就绪"
for _ in $(seq 60); do curl -fsS "${HOMESERVER_URL:-http://127.0.0.1:50000}/health" >/dev/null 2>&1 && break; sleep 2; done

if [[ -n $me && -z $my_pass ]]; then
  read -rsp "设置 @$me:$SERVER_NAME 的密码: " my_pass; echo
fi
echo "▶ 创建账号"
register "$TEST_USER" "$TEST_PASSWORD" no
[[ -n $me ]] && register "$me" "$my_pass" no
register "$QWEN_BOT_USER" "$QWEN_BOT_PASSWORD" no
register "$CLAUDE_BOT_USER" "$CLAUDE_BOT_PASSWORD" no
register "$VOICE_BOT_USER" "$VOICE_BOT_PASSWORD" no
register "$MAC_BOT_USER" "$MAC_BOT_PASSWORD" no
register "$UBUNTU_BOT_USER" "$UBUNTU_BOT_PASSWORD" no
register "$CLAUDE_CODE_BOT_USER" "$CLAUDE_CODE_BOT_PASSWORD" no

echo "▶ 重启 AI 服务以完成登录"
docker compose restart qwen-bot voice-agent >/dev/null
echo "✔ 完成。App 服务器 http://$PUBLIC_HOST:50000"
echo "  账号：$TEST_USER / $TEST_PASSWORD"
[[ -n $me ]] && echo "  另建的账号：$me"
true
