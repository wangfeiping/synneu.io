#!/usr/bin/env bash
# 创建账号：你自己（管理员）+ 三个 AI 账号（qwen / claude / voice）。可重复执行。
#   ./scripts/create-users.sh <你的用户名> [密码]
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a

me=${1:?用法: $0 <你的用户名> [密码]}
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
for _ in $(seq 60); do curl -fsS http://localhost:8008/health >/dev/null 2>&1 && break; sleep 2; done

if [[ -z $my_pass ]]; then
  read -rsp "设置 @$me:$SERVER_NAME 的密码: " my_pass; echo
fi
echo "▶ 创建账号"
register "$me" "$my_pass" yes
register "$QWEN_BOT_USER" "$QWEN_BOT_PASSWORD" no
register "$CLAUDE_BOT_USER" "$CLAUDE_BOT_PASSWORD" no
register "$VOICE_BOT_USER" "$VOICE_BOT_PASSWORD" no

echo "▶ 重启 AI 服务以完成登录"
docker compose restart qwen-bot voice-agent >/dev/null
echo "✔ 完成。App 里填写服务器 http://$PUBLIC_HOST:8008，用 $me 登录，和 @$QWEN_BOT_USER:$SERVER_NAME 开始聊天。"
