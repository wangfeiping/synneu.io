#!/usr/bin/env bash
# 创建账号：默认测试管理员（.env 的 TEST_USER）+ AI 账号（qwen / claude / voice / mac）
# + 可选的你自己的管理员账号。可重复执行。
#   ./scripts/create-users.sh                     # 只建测试账号和 AI 账号
#   ./scripts/create-users.sh <你的用户名> [密码]   # 另外再建一个你自己的管理员账号
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a

me=${1:-}
my_pass=${2:-}

register() { # user password admin(yes/no)
  local flag=--no-admin; [[ $3 == yes ]] && flag=--admin
  if out=$(docker compose exec -T synapse register_new_matrix_user \
      -u "$1" -p "$2" $flag -k "$SYNAPSE_REGISTRATION_SECRET" http://localhost:50000 2>&1); then
    echo "  ✔ @$1:$SERVER_NAME"
  elif grep -q "User ID already taken" <<<"$out"; then
    echo "  · @$1:$SERVER_NAME 已存在"
  else
    echo "  ✘ @$1: $out"; return 1
  fi
}

echo "▶ 等待 Synapse 就绪"
for _ in $(seq 60); do curl -fsS http://localhost:50000/health >/dev/null 2>&1 && break; sleep 2; done

if [[ -n $me && -z $my_pass ]]; then
  read -rsp "设置 @$me:$SERVER_NAME 的密码: " my_pass; echo
fi
echo "▶ 创建账号"
register "$TEST_USER" "$TEST_PASSWORD" yes
[[ -n $me ]] && register "$me" "$my_pass" yes
register "$QWEN_BOT_USER" "$QWEN_BOT_PASSWORD" no
register "$CLAUDE_BOT_USER" "$CLAUDE_BOT_PASSWORD" no
register "$VOICE_BOT_USER" "$VOICE_BOT_PASSWORD" no
register "$MAC_BOT_USER" "$MAC_BOT_PASSWORD" no

echo "▶ 重启 AI 服务以完成登录"
docker compose restart qwen-bot voice-agent >/dev/null
echo "✔ 完成。App 服务器 http://$PUBLIC_HOST:50000"
echo "  测试账号（管理员）：$TEST_USER / $TEST_PASSWORD"
[[ -n $me ]] && echo "  你的账号：$me"
true
