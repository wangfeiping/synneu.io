#!/usr/bin/env bash
# 准备 Mac 上的通信服务程序（官方没有 macOS 成品，Synapse 和 LiveKit 从源码编译）。版本和 docker-compose.yml 一致。
#   ./build.sh synapse | livekit | caddy | rtc-auth | tailscale
# 编译工具只放在 build/ 里，不改系统；编译完可以删掉 build/。
set -euo pipefail
cd "$(dirname "$0")"
DIR=$(pwd) B=$(pwd)/build
export PATH="$HOME/.local/bin:$PATH"
SYNAPSE=1.167.1 LIVEKIT=v1.14.1 TAILSCALE=1.106.6
GO=go1.27.5.darwin-arm64.tar.gz GO_SHA=fc3e42ad253316ca380b8c79650e5949a2070035240bcba14020400eef19d2b0
CADDY=2.11.9 CADDY_SHA=d075afc620376679a77b453399bf7ada264cab3280b2833e4ed1372abc0c1c13
[[ $(uname -sm) == "Darwin arm64" ]] || { echo "只支持 Apple 芯片的 Mac"; exit 1; }
mkdir -p "$B" bin
get() { # 地址 sha256 文件
  curl -fsSL --retry 3 -o "$3" "$1"
  echo "$2  $3" | shasum -a 256 -c - >/dev/null || { rm -f "$3"; echo "✘ 校验不对：$1"; exit 1; }
}
get_go() {
  [[ -x $B/go/bin/go ]] || { get "https://go.dev/dl/$GO" "$GO_SHA" "$B/$GO"; tar xzf "$B/$GO" -C "$B"; }
}
case ${1:-} in
synapse)
  [[ $(cat synapse-venv/.version 2>/dev/null) == "$SYNAPSE" ]] && exit 0
  export RUSTUP_HOME=$B/rustup CARGO_HOME=$B/cargo
  if [[ ! -x $CARGO_HOME/bin/cargo ]]; then
    U=https://static.rust-lang.org/rustup/dist/aarch64-apple-darwin/rustup-init
    get $U "$(curl -fsSL $U.sha256 | cut -d' ' -f1)" "$B/rustup-init"
    chmod +x "$B/rustup-init"; "$B/rustup-init" -y -q --profile minimal --no-modify-path
  fi
  export PATH="$CARGO_HOME/bin:$PATH"
  uv venv -q --allow-existing -p 3.12 synapse-venv
  VIRTUAL_ENV=$DIR/synapse-venv uv pip install -q "matrix-synapse==$SYNAPSE"
  echo "$SYNAPSE" > synapse-venv/.version ;;
livekit)
  [[ -x bin/livekit-server && $(bin/livekit-server --version) == *"${LIVEKIT#v}"* ]] && exit 0
  get_go
  export GOPATH=$B/gopath GOCACHE=$B/gocache GOFLAGS=-modcacherw
  [[ -d $B/livekit ]] || git clone -q --depth 1 --branch "$LIVEKIT" https://github.com/livekit/livekit.git "$B/livekit"
  (cd "$B/livekit" && "$B/go/bin/go" build -trimpath -ldflags "-s -w" -o "$DIR/bin/livekit-server" ./cmd/server) ;;
caddy)
  [[ -x bin/caddy && $(bin/caddy version) == "v$CADDY "* ]] && exit 0
  get "https://github.com/caddyserver/caddy/releases/download/v$CADDY/caddy_${CADDY}_mac_arm64.tar.gz" "$CADDY_SHA" "$B/caddy.tgz"
  tar xzf "$B/caddy.tgz" -C bin caddy ;;
tailscale) # 图形版要登录桌面后才运行，所以编译开源版 tailscaled；安装见 scripts/install-tailscale.sh
  [[ -x bin/tailscaled && $(bin/tailscaled --version) == "$TAILSCALE"* ]] && exit 0
  get_go
  export GOPATH=$B/gopath GOCACHE=$B/gocache GOFLAGS=-modcacherw GOBIN=$DIR/bin
  V=tailscale.com/version
  "$B/go/bin/go" install -trimpath -ldflags "-s -w -X $V.shortStamp=$TAILSCALE -X $V.longStamp=$TAILSCALE" "tailscale.com/cmd/tailscale@v$TAILSCALE" "tailscale.com/cmd/tailscaled@v$TAILSCALE" ;;
rtc-auth)
  uv venv -q --allow-existing -p 3.12 rtc-auth/.venv
  VIRTUAL_ENV=$DIR/rtc-auth/.venv uv pip install -q -r rtc-auth/requirements.txt ;;
*) sed -n 2,5p "$0"; exit 1 ;;
esac
echo "✔ $1"
