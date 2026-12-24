#!/usr/bin/env bash
# 在运行 servers/ 的 Ubuntu 上安装 / 更新 @ubuntu（需要 root）：
#   sudo ./bot/deploy/install-ubuntu.sh            安装或更新并启动
#   sudo ./bot/deploy/install-ubuntu.sh uninstall  移除服务、授权和程序（保留 /var/lib/synneu-bot 和系统用户）
# 会用 apt 安装 xvfb、openbox、xdotool（@ubuntu 的虚拟桌面）；没有 Google Chrome 时不安装桌面部分的服务。
# 会创建：系统用户 synneu-bot（文字）、synneu-voice（通话）和 synneu-desktop（虚拟桌面和浏览器）、/opt/synneu-bot、/etc/synneu-bot/、/usr/local/lib/synneu-bot/op、
#         四个 systemd 单元、一条 polkit 规则。不修改 docker、sudo 和其他服务的配置。
set -euo pipefail
cd "$(dirname "$0")/../.."                      # servers/
[[ $EUID == 0 ]] || { echo "请用 sudo 运行"; exit 1; }
U=synneu-bot; V=synneu-voice; D=synneu-desktop; APP=/opt/synneu-bot; SRC=bot/deploy/ubuntu

if [[ ${1:-} == uninstall ]]; then
  systemctl disable --now synneu-bot synneu-bot-voice synneu-bot-desktop 2>/dev/null || true
  rm -f /etc/systemd/system/synneu-bot.service /etc/systemd/system/synneu-bot-voice.service /etc/systemd/system/synneu-bot-desktop.service /etc/systemd/system/synneu-op@.service /etc/polkit-1/rules.d/50-synneu-bot.rules
  rm -rf "$APP" /etc/synneu-bot /usr/local/lib/synneu-bot
  systemctl daemon-reload
  echo "✔ 已移除（保留 /var/lib/synneu-bot、synneu-bot-voice、synneu-bot-desktop，用户 $U、$V、$D，以及 apt 安装的软件包）"; exit 0
fi

val() { grep -m1 "^$1=" .env | cut -d= -f2- | sed -e 's/^"\(.*\)"$/\1/'; }
url() { local v; v=$(val "$1" || true); echo "${v:-$2}"; }   # 服务地址：.env 里没有或留空时用默认值
[[ -f .env ]] || { echo "✘ 没有 servers/.env，先运行 scripts/init.sh"; exit 1; }
for k in SERVER_NAME TEST_USER UBUNTU_BOT_USER UBUNTU_BOT_PASSWORD GATEWAY_TOKEN_UBUNTU LIVEKIT_API_KEY LIVEKIT_API_SECRET; do
  [[ -n $(val $k || true) ]] || { echo "✘ .env 里没有 $k，先运行 scripts/init.sh"; exit 1; }
done
UV=$(command -v uv || true)
[[ -n $UV || -z ${SUDO_USER:-} ]] || UV=$(getent passwd "$SUDO_USER" | cut -d: -f6)/.local/bin/uv
[[ -x $UV ]] || { echo "✘ 没有找到 uv（https://docs.astral.sh/uv/）"; exit 1; }

DESKTOP=1
[[ -x /opt/google/chrome/chrome ]] || { DESKTOP=0; echo "⚠ 没有 Google Chrome：@ubuntu 将不能使用浏览器和桌面应用，装好后重新运行本脚本"; }
if [[ $DESKTOP == 1 ]]; then
  echo "▶ 虚拟桌面需要的软件包"
  PKGS=(xvfb openbox xdotool dbus-daemon at-spi2-core python3-gi gir1.2-atspi-2.0)
  dpkg -s "${PKGS[@]}" >/dev/null 2>&1 || { apt-get update -q || true; DEBIAN_FRONTEND=noninteractive apt-get install -yq --no-install-recommends "${PKGS[@]}"; }
fi

echo "▶ 系统用户 $U、$V、$D"
id "$U" >/dev/null 2>&1 || useradd --system --user-group --home-dir /var/lib/synneu-bot --shell /usr/sbin/nologin "$U"
[[ $(id -nG "$U") == "$U" ]] || { echo "✘ $U 属于其他组（$(id -nG "$U")），拒绝继续"; exit 1; }
# 通话端用另一个用户：它有 LiveKit 密钥（能冒充任何人打电话，包括打给 @mac），文字端执行的命令不能读到
id "$V" >/dev/null 2>&1 || useradd --system --gid "$U" --home-dir /var/lib/synneu-bot-voice --shell /usr/sbin/nologin "$V"
[[ $(id -nG "$V") == "$U" ]] || { echo "✘ $V 属于其他组（$(id -nG "$V")），拒绝继续"; exit 1; }
# 桌面也用另一个用户：网页内容不可信，不能让它读到 bot 的对话、审计和密钥
id "$D" >/dev/null 2>&1 || useradd --system --gid "$U" --home-dir /var/lib/synneu-bot-desktop --shell /usr/sbin/nologin "$D"
[[ $(id -nG "$D") == "$U" ]] || { echo "✘ $D 属于其他组（$(id -nG "$D")），拒绝继续"; exit 1; }

echo "▶ 程序和依赖"
install -d -m 755 "$APP" /usr/local/lib/synneu-bot
rm -rf "$APP/app.new"; install -d -m 755 "$APP/app.new/profiles"
cp -r bot/main.py bot/core bot/policy bot/tools bot/agents bot/voice bot/desktop "$APP/app.new/"
cp bot/profiles/ubuntu.yaml "$APP/app.new/profiles/"
find "$APP/app.new" -name __pycache__ -prune -exec rm -rf {} +
chown -R root:root "$APP/app.new"; chmod -R u=rwX,go=rX "$APP/app.new"
export UV_PYTHON_INSTALL_DIR=$APP/python UV_CACHE_DIR=$APP/cache
"$UV" venv -q --allow-existing --managed-python -p 3.12 "$APP/venv"
VIRTUAL_ENV=$APP/venv "$UV" pip install -q -r bot/requirements-operator.txt -r bot/desktop/requirements.txt
rm -rf "$APP/cache" "$APP/app"; mv "$APP/app.new" "$APP/app"

echo "▶ 配置、固定操作和授权"
install -d -m 700 /etc/synneu-bot
( umask 077; cat > /etc/synneu-bot/env <<ENV
HOMESERVER_URL=$(url HOMESERVER_URL http://127.0.0.1:50000)
MATRIX_USER=@$(val UBUNTU_BOT_USER):$(val SERVER_NAME)
MATRIX_PASSWORD=$(val UBUNTU_BOT_PASSWORD)
ALLOWED_USERS=@$(val TEST_USER):$(val SERVER_NAME)
GATEWAY_URL=$(url GATEWAY_URL http://127.0.0.1:50004/v1)
GATEWAY_TOKEN=$(val GATEWAY_TOKEN_UBUNTU)
STATE_DIR=/var/lib/synneu-bot/state
ENV
  { grep -v '^STATE_DIR=' /etc/synneu-bot/env; cat <<ENV
STATE_DIR=/var/lib/synneu-bot-voice/state
BOT_PROFILE=ubuntu
LIVEKIT_URL=$(url LIVEKIT_URL ws://127.0.0.1:50002)
LIVEKIT_API_KEY=$(val LIVEKIT_API_KEY)
LIVEKIT_API_SECRET=$(val LIVEKIT_API_SECRET)
ENV
  } > /etc/synneu-bot/voice.env
)
install -m 755 "$SRC/op" /usr/local/lib/synneu-bot/op
install -m 644 "$SRC/synneu-bot.service" "$SRC/synneu-op@.service" /etc/systemd/system/
# 通话端的单元由文字端的生成，沙箱设置只写一份
sed -e 's/（@ubuntu）/（@ubuntu 通话）/' -e "s/^User=.*/User=$V/" -e 's|^EnvironmentFile=.*|EnvironmentFile=/etc/synneu-bot/voice.env|' \
    -e 's|main.py ubuntu$|-m voice.agent start|' -e 's/^StateDirectory=.*/StateDirectory=synneu-bot-voice/' \
    "$SRC/synneu-bot.service" > /etc/systemd/system/synneu-bot-voice.service
[[ $(grep -cE "^User=$V\$|voice\.env\$|-m voice\.agent start\$|^StateDirectory=synneu-bot-voice\$" /etc/systemd/system/synneu-bot-voice.service) == 4 ]] \
  || { echo "✘ 生成通话端的 systemd 单元失败"; exit 1; }
install -m 644 "$SRC/50-synneu-bot.rules" /etc/polkit-1/rules.d/
[[ $DESKTOP == 0 ]] || install -m 644 "$SRC/synneu-bot-desktop.service" /etc/systemd/system/
systemctl daemon-reload
[[ $DESKTOP == 0 ]] || { systemctl enable -q synneu-bot-desktop; systemctl restart synneu-bot-desktop; }
systemctl enable -q synneu-bot synneu-bot-voice
systemctl restart synneu-bot synneu-bot-voice

echo "▶ 检查权限"
fail=0
check() { if "${@:2}" >/dev/null 2>&1; then echo "  ✘ $1"; fail=1; else echo "  ✔ $1：不能"; fi; }
as() { runuser -u "$U" -- "$@"; }
check "读取 servers/.env" as cat "$PWD/.env"
check "读取 servers/data" as ls "$PWD/data"
check "读取自己的密钥文件" as cat /etc/synneu-bot/env
check "读取通话端的密钥" as sh -c 'cat /proc/$(systemctl show -p MainPID --value synneu-bot-voice)/environ'
check "使用 docker" as docker ps
check "修改程序" as touch "$APP/app/main.py"
check "重启其他服务" as systemctl restart --no-ask-password cron
as systemctl start --no-ask-password synneu-op@status.service && echo "  ✔ 固定操作可用" || { echo "  ✘ 固定操作不可用"; fail=1; }
sleep 5
for s in synneu-bot synneu-bot-voice; do
  systemctl is-active -q $s && echo "  ✔ $s 已启动" || { echo "  ✘ $s 没有启动：journalctl -u $s -n 30"; fail=1; }
done
if [[ $DESKTOP == 1 ]]; then
  # 用 bot 的身份让浏览器打开网页；再确认网页访问不了本机的服务
  ask() { runuser -u "$U" -- "$APP/venv/bin/python" -c '
import json, socket, sys
s = socket.socket(socket.AF_UNIX); s.settimeout(70); s.connect("/run/synneu-desktop/sock")
s.sendall(json.dumps({"op": "browse", "url": sys.argv[1]}).encode() + b"\n")
r = json.loads(b"".join(iter(lambda: s.recv(65536), b"")))
sys.exit(0 if "ok" in r else r.get("error", "失败"))' "$1"; }
  if ask https://example.com; then echo "  ✔ 浏览器可用"; else echo "  ✘ 浏览器不可用：journalctl -u synneu-bot-desktop -n 30"; fail=1; fi
  check "网页访问本机服务" ask http://127.0.0.1:11434
  as_d() { runuser -u "$D" -- "$@"; }
  check "桌面读取 bot 的数据" as_d ls /var/lib/synneu-bot
  check "桌面读取 servers/.env" as_d cat "$PWD/.env"
fi
[[ $fail == 0 ]] && echo "✔ 完成。日志：journalctl -u synneu-bot -u synneu-bot-voice -u synneu-bot-desktop -f；审计：journalctl -t synneu-bot-audit" || exit 1
