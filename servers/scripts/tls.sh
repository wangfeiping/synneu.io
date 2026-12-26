#!/usr/bin/env bash
# 生成 HTTPS 用的私有根证书和服务器证书（可重复执行：没有变化就什么都不做）
#   data/tls/ca/ca.key          根证书的签名密钥。只留在这台机器上，不挂进任何容器；丢了要重新打包 App
#   data/tls/ca/ca.crt          根证书，build-apk.sh 把它打包进 APK。里面没有 IP 地址
#   data/tls/server/server.*    nginx（compose 的 tls 服务）用的密钥和证书
#
# 证书里的地址：本机、.env 的 PUBLIC_HOST、SYNNEU_SERVER_HOST、TAILSCALE_HOST（同名环境变量优先），以及命令行参数里的其他 IP / 域名。
# 地址变了：重新运行本脚本，它会换证书并让 nginx 重新加载；App 信任的是根证书，不用因为换证书重新打包。
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
env_val() { sed -n "s/^$1=//p" .env | tail -1; }
extra_host=${SYNNEU_SERVER_HOST:-$(env_val SYNNEU_SERVER_HOST)}
PUBLIC_HOST=$(env_val PUBLIC_HOST)
TAILSCALE_HOST=$(env_val TAILSCALE_HOST)
ca=data/tls/ca srv=data/tls/server
mkdir -p "$ca" "$srv"

if [[ ! -f $ca/ca.key ]]; then
  [[ ! -f $ca/ca.crt ]] || { echo "✘ 有 $ca/ca.crt 但缺少 ca.key。确认不要旧证书后删掉 $ca/ca.crt 再运行（App 要重新打包）" >&2; exit 1; }
  echo "▶ 生成根证书"
  openssl ecparam -name prime256v1 -genkey -noout -out "$ca/ca.key"
fi
if [[ ! -f $ca/ca.crt ]]; then
  openssl req -x509 -new -key "$ca/ca.key" -sha256 -days 3650 -subj "/CN=synneu private CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -out "$ca/ca.crt"
fi

# IP 和域名在证书里的写法不同
san="DNS:localhost,IP:127.0.0.1,IP:::1"
for h in "$PUBLIC_HOST" "$extra_host" "$TAILSCALE_HOST" "$@"; do
  h=${h#[}; h=${h%]}
  [[ -n $h ]] || continue
  if [[ $h == *:* || $h =~ ^[0-9.]+$ ]]; then e="IP:$h"; else e="DNS:$h"; fi
  [[ ",$san," == *",$e,"* ]] || san+=",$e"
done

if [[ -f $srv/server.crt && $(cat "$srv/san" 2>/dev/null) == "$san" ]] \
   && openssl x509 -in "$srv/server.crt" -noout -checkend $((60 * 86400)) >/dev/null \
   && openssl verify -CAfile "$ca/ca.crt" "$srv/server.crt" >/dev/null 2>&1; then
  echo "✔ 证书没有变化，有效期到 $(openssl x509 -in "$srv/server.crt" -noout -enddate | cut -d= -f2)"
  exit 0
fi

echo "▶ 签发服务器证书"
tmp=$(mktemp -d "$srv/.new.XXXX"); trap 'rm -rf "$tmp"' EXIT
openssl ecparam -name prime256v1 -genkey -noout -out "$tmp/server.key"
openssl req -new -key "$tmp/server.key" -subj "/CN=synneu server" -out "$tmp/csr"
openssl x509 -req -in "$tmp/csr" -CA "$ca/ca.crt" -CAkey "$ca/ca.key" -sha256 -days 3600 \
  -set_serial "0x$(openssl rand -hex 16)" -out "$tmp/server.crt" 2>/dev/null \
  -extfile <(printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=%s\n' "$san")
openssl verify -CAfile "$ca/ca.crt" "$tmp/server.crt" >/dev/null
mv "$tmp/server.key" "$tmp/server.crt" "$srv/"
echo "$san" > "$srv/san"
echo "✔ 已签发，包含 $(tr ',' '\n' <<<"$san" | wc -l) 个地址"
if [[ -n $(docker compose ps -q tls 2>/dev/null) ]]; then
  docker compose exec -T tls nginx -s reload && echo "✔ nginx 已重新加载"
fi
