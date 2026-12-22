#!/usr/bin/env bash
# 创建账号：用户（.env 的 ACCOUNT_USER，管理员）+ 测试账号（TEST_USER，普通用户）+ AI 账号（qwen / claude / voice / mac / ubuntu）。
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
for _ in $(seq 60); do curl -fsS http://localhost:50000/health >/dev/null 2>&1 && break; sleep 2; done

if [[ -n $me && -z $my_pass ]]; then
  read -rsp "设置 @$me:$SERVER_NAME 的密码: " my_pass; echo
fi
echo "▶ 创建账号"
register "$ACCOUNT_USER" "$ACCOUNT_PASSWORD" yes
register "$TEST_USER" "$TEST_PASSWORD" no
[[ -n $me ]] && register "$me" "$my_pass" no
register "$QWEN_BOT_USER" "$QWEN_BOT_PASSWORD" no
register "$CLAUDE_BOT_USER" "$CLAUDE_BOT_PASSWORD" no
register "$VOICE_BOT_USER" "$VOICE_BOT_PASSWORD" no
register "$MAC_BOT_USER" "$MAC_BOT_PASSWORD" no
register "$UBUNTU_BOT_USER" "$UBUNTU_BOT_PASSWORD" no

# 旧版本把测试账号建成了管理员：它的密码会打包进 APK，拿到的人能重置任何账号的密码，所以取消
echo "▶ 确认测试账号不是管理员"
python3 - <<'PY'
import json, os, urllib.request
HS, sn = "http://127.0.0.1:50000", os.environ["SERVER_NAME"]
def call(method, path, body=None, token=None):
    req = urllib.request.Request(HS + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    return json.load(urllib.request.urlopen(req, timeout=15))
token = call("POST", "/_matrix/client/v3/login", {"type": "m.login.password", "password": os.environ["ACCOUNT_PASSWORD"],
             "identifier": {"type": "m.id.user", "user": os.environ["ACCOUNT_USER"]}})["access_token"]
path = f"/_synapse/admin/v1/users/@{os.environ['TEST_USER']}:{sn}/admin"
if call("GET", path, token=token)["admin"]:
    call("PUT", path, {"admin": False}, token)
    print("  ✔ 已取消管理员身份")
else:
    print("  · 已经是普通用户")
call("POST", "/_matrix/client/v3/logout", {}, token)
PY

echo "▶ 重启 AI 服务以完成登录"
docker compose restart qwen-bot voice-agent >/dev/null
echo "✔ 完成。App 服务器 http://$PUBLIC_HOST:50000"
echo "  账号（管理员）：$ACCOUNT_USER，密码在 .env 的 ACCOUNT_PASSWORD"
echo "  测试账号：$TEST_USER / $TEST_PASSWORD"
[[ -n $me ]] && echo "  另建的账号：$me"
true
