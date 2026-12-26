#!/usr/bin/env bash
# 用同一个私有根证书给 Mac 签发服务器证书并传过去，这样已安装的 App 直接信任它。根证书的签名密钥不离开本机。
#   ./scripts/tls-mac.sh <ssh 主机> <IP 或域名>...     地址变了就重新运行
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
(( $# >= 2 )) || { sed -n 2,3p "$0"; exit 1; }
host=$1 san="DNS:localhost,IP:127.0.0.1"; shift
for h in "$@"; do if [[ $h == *:* || $h =~ ^[0-9.]+$ ]]; then san+=",IP:$h"; else san+=",DNS:$h"; fi; done
ca=data/tls/ca tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
openssl ecparam -name prime256v1 -genkey -noout -out "$tmp/server.key"
openssl req -new -key "$tmp/server.key" -subj "/CN=synneu mac" -out "$tmp/csr"
openssl x509 -req -in "$tmp/csr" -CA "$ca/ca.crt" -CAkey "$ca/ca.key" -sha256 -days 3600 -set_serial "0x$(openssl rand -hex 16)" \
  -out "$tmp/server.crt" 2>/dev/null \
  -extfile <(printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=%s\n' "$san")
openssl verify -CAfile "$ca/ca.crt" "$tmp/server.crt" >/dev/null
ssh "$host" 'umask 077; mkdir -p ~/synneu/server/tls'
scp -q "$tmp/server.key" "$tmp/server.crt" "$host:synneu/server/tls/"
ssh "$host" 'launchctl kickstart -k "gui/$(id -u)/io.synneu.https" 2>/dev/null || true'
echo "✔ 已签发并传到 $host：$san"
