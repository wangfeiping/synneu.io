#!/usr/bin/env bash
# 构建安卓 APK（arm64），把 servers/.env 里的 test 账号内置进 App（登录页一键登录）。
#   ./servers/scripts/build-apk.sh            # 内置 test 账号
#   NO_TEST_ACCOUNT=1 ./servers/scripts/build-apk.sh
# App 默认连接的服务器：.env 的 SYNNEU_SERVER_HOST（IPv4 / IPv6 / 域名；同名环境变量优先），留空时用 PUBLIC_HOST。
# 有 servers/data/tls/ca/ca.crt（scripts/tls.sh 生成）时用 HTTPS：端口 50010（Matrix）/ 50011（令牌服务），并把根证书打包进 App；
# 没有时用明文 HTTP：50000 / 50001。见 servers/README.md“HTTPS”。
#   SYNNEU_SERVER_HOST=<地址> ./servers/scripts/build-apk.sh
# .env 的 TEST_FEATURES=true 时，App 菜单里有“允许录屏录到通话声音”开关（同名环境变量优先）；false 或留空则不显示。
# 产物：build/app/outputs/flutter-apk/app-arm64-v8a-release.apk 和同目录的 synneu-android-arm64.zip
# 注意：内置的密码可以从 APK 里提取出来，而 test 能指挥 @mac 和 @ubuntu：APK 不要外传。
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
server_host=${SYNNEU_SERVER_HOST:-}
test_features=${TEST_FEATURES:-}
scheme=http; mx_port=50000; auth_port=50001
ca=$root/servers/data/tls/ca/ca.crt
if [[ -f $ca ]]; then scheme=https; mx_port=50010; auth_port=50011; fi
set -a; source "$root/servers/.env"; set +a
server_host=${server_host:-${SYNNEU_SERVER_HOST:-$PUBLIC_HOST}}
test_features=${test_features:-${TEST_FEATURES:-false}}
[[ $test_features == true || $test_features == false ]] ||
  { echo "✘ TEST_FEATURES 只能是 true 或 false" >&2; exit 1; }
echo "测试功能（录屏录通话声音的开关）：$test_features"
server_host=${server_host#[}; server_host=${server_host%]}
# IPv6 地址在 URL 里要加方括号
if [[ $server_host == *:* ]]; then url_host="[$server_host]"; else url_host=$server_host; fi
echo "App 默认服务器：$scheme://$url_host:$mx_port（令牌服务 :$auth_port）"

export PATH="${FLUTTER_HOME:-$HOME/development/flutter-3.38}/bin:$PATH"
export JAVA_HOME="${JAVA_HOME:-$HOME/.local/share/jdk/jdk-17.0.21.1+2}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Android/Sdk}"

# 构建标识（版本号 + 时间），显示在 App“私有通信网络”页右上角菜单里，用来确认手机上装的是哪个包
defines=(--dart-define="SYNNEU_BUILD=$(grep -m1 '^version:' pubspec.yaml | awk '{print $2}') $(date '+%m-%d %H:%M')")
defines+=(--dart-define="SYNNEU_HOMESERVER=$scheme://$url_host:$mx_port" --dart-define="SYNNEU_RTC_AUTH=$scheme://$url_host:$auth_port")
defines+=(--dart-define="TEST_FEATURES=$test_features")
if [[ $scheme == https ]]; then
  # 证书里没有这个地址的话 App 会拒绝连接：先运行 tls.sh
  grep -qE "(IP|DNS):$server_host(,|$)" "$root/servers/data/tls/server/san" ||
    { echo "✘ 服务器证书不包含默认服务器地址，先运行 ./servers/scripts/tls.sh" >&2; exit 1; }
  defines+=(--dart-define="SYNNEU_CA_CERT=$(base64 -w0 "$ca")")
fi
# 默认地址不是局域网地址时，内置局域网备用地址：家里 Wi-Fi 的 IPv6 失效时自动改用它
if [[ $url_host != "$PUBLIC_HOST" && -n ${SERVER_IDENTITY_KEY:-} ]]; then
  echo "局域网备用地址：$scheme://$PUBLIC_HOST:$mx_port"
  defines+=(--dart-define="SYNNEU_LAN_HOMESERVER=$scheme://$PUBLIC_HOST:$mx_port"
            --dart-define="SYNNEU_LAN_RTC_AUTH=$scheme://$PUBLIC_HOST:$auth_port"
            --dart-define="SYNNEU_IDENTITY_KEY=$SERVER_IDENTITY_KEY")
fi
if [[ -z ${NO_TEST_ACCOUNT:-} ]]; then
  defines+=(--dart-define="SYNNEU_TEST_USER=$TEST_USER" --dart-define="SYNNEU_TEST_PASSWORD=$TEST_PASSWORD")
fi

cd "$root"
flutter build apk --release --split-per-abi --target-platform android-arm64 \
  --obfuscate --split-debug-info=build/debug-info "${defines[@]}"
# flutter 会自动改写这两个文件，恢复原样
git checkout -- analysis_options.yaml android/gradle.properties 2>/dev/null || true

out=build/app/outputs/flutter-apk
rm -f "$out/synneu-android-arm64.zip"
# pigz -11（zopfli）比 zip -9 小约 1MB；加大分块（-b）和拆分数（-J）再小一点，才能过 30 MiB 的上传限制
(cd "$out" && cp app-arm64-v8a-release.apk synneu.apk && if command -v pigz >/dev/null; then
   pigz -11 -b 1024 -J 300 -K synneu.apk && mv synneu.apk.zip synneu-android-arm64.zip
 else zip -q -9 synneu-android-arm64.zip synneu.apk && rm synneu.apk; fi)
ls -l "$out/app-arm64-v8a-release.apk" "$out/synneu-android-arm64.zip"
if (( $(stat -c %s "$out/synneu-android-arm64.zip") > 30 * 1024 * 1024 )); then
  echo "⚠ zip 超过 30 MiB，可能发不到手机上" >&2
fi
