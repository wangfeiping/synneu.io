#!/usr/bin/env bash
# 在运行 servers/ 的 Ubuntu 上安装 / 更新 @ubuntu（需要 root）：
#   sudo ./bot/deploy/install-ubuntu.sh            安装或更新并启动
#   sudo ./bot/deploy/install-ubuntu.sh uninstall  移除服务、授权和程序（保留 /var/lib/synneu-bot 和系统用户）
# 会创建：系统用户 synneu-bot、/opt/synneu-bot、/etc/synneu-bot/env、/usr/local/lib/synneu-bot/op、
#         两个 systemd 单元、一条 polkit 规则。不修改 docker、sudo 和其他服务的配置。
set -euo pipefail
cd "$(dirname "$0")/../.."                      # servers/
[[ $EUID == 0 ]] || { echo "请用 sudo 运行"; exit 1; }
U=synneu-bot; APP=/opt/synneu-bot; SRC=bot/deploy/ubuntu

if [[ ${1:-} == uninstall ]]; then
  systemctl disable --now synneu-bot 2>/dev/null || true
  rm -f /etc/systemd/system/synneu-bot.service /etc/systemd/system/synneu-op@.service /etc/polkit-1/rules.d/50-synneu-bot.rules
  rm -rf "$APP" /etc/synneu-bot /usr/local/lib/synneu-bot
  systemctl daemon-reload
  echo "✔ 已移除（保留 /var/lib/synneu-bot 和用户 $U）"; exit 0
fi

val() { grep -m1 "^$1=" .env | cut -d= -f2- | sed -e 's/^"\(.*\)"$/\1/'; }
[[ -f .env ]] || { echo "✘ 没有 servers/.env，先运行 scripts/init.sh"; exit 1; }
for k in SERVER_NAME ACCOUNT_USER UBUNTU_BOT_USER UBUNTU_BOT_PASSWORD GATEWAY_TOKEN_UBUNTU; do
  [[ -n $(val $k || true) ]] || { echo "✘ .env 里没有 $k，先运行 scripts/init.sh"; exit 1; }
done
# 测试账号的密码会打包进 APK，不能操作服务器
[[ $(val ACCOUNT_USER) != "$(val TEST_USER)" ]] || { echo "✘ ACCOUNT_USER 不能是测试账号"; exit 1; }
UV=$(command -v uv || true)
[[ -n $UV || -z ${SUDO_USER:-} ]] || UV=$(getent passwd "$SUDO_USER" | cut -d: -f6)/.local/bin/uv
[[ -x $UV ]] || { echo "✘ 没有找到 uv（https://docs.astral.sh/uv/）"; exit 1; }

echo "▶ 系统用户 $U"
id "$U" >/dev/null 2>&1 || useradd --system --user-group --home-dir /var/lib/synneu-bot --shell /usr/sbin/nologin "$U"
[[ $(id -nG "$U") == "$U" ]] || { echo "✘ $U 属于其他组（$(id -nG "$U")），拒绝继续"; exit 1; }

echo "▶ 程序和依赖"
install -d -m 755 "$APP" /usr/local/lib/synneu-bot
rm -rf "$APP/app.new"; install -d -m 755 "$APP/app.new/profiles"
cp -r bot/main.py bot/core bot/policy bot/tools bot/agents bot/voice "$APP/app.new/"
cp bot/profiles/ubuntu.yaml "$APP/app.new/profiles/"
find "$APP/app.new" -name __pycache__ -prune -exec rm -rf {} +
chown -R root:root "$APP/app.new"; chmod -R u=rwX,go=rX "$APP/app.new"
export UV_PYTHON_INSTALL_DIR=$APP/python UV_CACHE_DIR=$APP/cache
"$UV" venv -q --allow-existing --managed-python -p 3.12 "$APP/venv"
VIRTUAL_ENV=$APP/venv "$UV" pip install -q -r bot/requirements-operator.txt
rm -rf "$APP/cache" "$APP/app"; mv "$APP/app.new" "$APP/app"

echo "▶ 配置、固定操作和授权"
install -d -m 700 /etc/synneu-bot
( umask 077; cat > /etc/synneu-bot/env <<ENV
HOMESERVER_URL=http://127.0.0.1:50000
MATRIX_USER=@$(val UBUNTU_BOT_USER):$(val SERVER_NAME)
MATRIX_PASSWORD=$(val UBUNTU_BOT_PASSWORD)
ALLOWED_USERS=@$(val ACCOUNT_USER):$(val SERVER_NAME)
GATEWAY_URL=http://127.0.0.1:50004/v1
GATEWAY_TOKEN=$(val GATEWAY_TOKEN_UBUNTU)
STATE_DIR=/var/lib/synneu-bot/state
ENV
)
install -m 755 "$SRC/op" /usr/local/lib/synneu-bot/op
install -m 644 "$SRC/synneu-bot.service" "$SRC/synneu-op@.service" /etc/systemd/system/
install -m 644 "$SRC/50-synneu-bot.rules" /etc/polkit-1/rules.d/
systemctl daemon-reload
systemctl enable -q synneu-bot
systemctl restart synneu-bot

echo "▶ 检查权限"
fail=0
check() { if "${@:2}" >/dev/null 2>&1; then echo "  ✘ $1"; fail=1; else echo "  ✔ $1：不能"; fi; }
as() { runuser -u "$U" -- "$@"; }
check "读取 servers/.env" as cat "$PWD/.env"
check "读取 servers/data" as ls "$PWD/data"
check "读取自己的密钥文件" as cat /etc/synneu-bot/env
check "使用 docker" as docker ps
check "修改程序" as touch "$APP/app/main.py"
check "重启其他服务" as systemctl restart --no-ask-password cron
as systemctl start --no-ask-password synneu-op@status.service && echo "  ✔ 固定操作可用" || { echo "  ✘ 固定操作不可用"; fail=1; }
sleep 4
systemctl is-active -q synneu-bot && echo "  ✔ 服务已启动" || { echo "  ✘ 服务没有启动：journalctl -u synneu-bot -n 30"; fail=1; }
[[ $fail == 0 ]] && echo "✔ 完成。日志：journalctl -u synneu-bot -f；审计：journalctl -t synneu-bot-audit" || exit 1
