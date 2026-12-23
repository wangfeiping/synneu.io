#!/usr/bin/env bash
# 构建安卓 APK（arm64），把 servers/.env 里的 test 账号内置进 App（登录页一键登录）。
#   ./servers/scripts/build-apk.sh            # 内置 test 账号
#   NO_TEST_ACCOUNT=1 ./servers/scripts/build-apk.sh
# App 默认连接的服务器：环境变量 SYNNEU_SERVER_HOST（IPv4 / IPv6 / 域名），未设置时用 .env 的 PUBLIC_HOST。
# 端口固定：50000（Matrix）/ 50001（令牌服务），见 servers/README.md“端口”。
#   SYNNEU_SERVER_HOST=2400:2411:9eec:5900:31c:5294:3edd:546d ./servers/scripts/build-apk.sh
# 产物：build/app/outputs/flutter-apk/app-arm64-v8a-release.apk 和同目录的 synneu-android-arm64.zip
# 注意：内置的密码可以从 APK 里提取出来，而 test 能指挥 @mac 和 @ubuntu：APK 不要外传。
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
server_host=${SYNNEU_SERVER_HOST:-}
mx_port=50000; auth_port=50001
set -a; source "$root/servers/.env"; set +a
server_host=${server_host:-$PUBLIC_HOST}
server_host=${server_host#[}; server_host=${server_host%]}
# IPv6 地址在 URL 里要加方括号
if [[ $server_host == *:* ]]; then url_host="[$server_host]"; else url_host=$server_host; fi
echo "App 默认服务器：http://$url_host:$mx_port（令牌服务 :$auth_port）"

export PATH="${FLUTTER_HOME:-$HOME/development/flutter-3.38}/bin:$PATH"
export JAVA_HOME="${JAVA_HOME:-$HOME/.local/share/jdk/jdk-17.0.21.1+2}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Android/Sdk}"

# 构建标识（版本号 + 时间），显示在 App“私有通信网络”页右上角菜单里，用来确认手机上装的是哪个包
defines=(--dart-define="SYNNEU_BUILD=$(grep -m1 '^version:' pubspec.yaml | awk '{print $2}') $(date '+%m-%d %H:%M')")
defines+=(--dart-define="SYNNEU_HOMESERVER=http://$url_host:$mx_port" --dart-define="SYNNEU_RTC_AUTH=http://$url_host:$auth_port")
# 默认地址不是局域网地址时，内置局域网备用地址：家里 Wi-Fi 的 IPv6 失效时自动改用它
if [[ $url_host != "$PUBLIC_HOST" && -n ${SERVER_IDENTITY_KEY:-} ]]; then
  echo "局域网备用地址：http://$PUBLIC_HOST:$mx_port"
  defines+=(--dart-define="SYNNEU_LAN_HOMESERVER=http://$PUBLIC_HOST:$mx_port"
            --dart-define="SYNNEU_LAN_RTC_AUTH=http://$PUBLIC_HOST:$auth_port"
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
# pigz -11（zopfli）比 zip -9 小约 1MB，方便过 30MB 的上传限制
(cd "$out" && cp app-arm64-v8a-release.apk synneu.apk && if command -v pigz >/dev/null; then
   pigz -11 -K synneu.apk && mv synneu.apk.zip synneu-android-arm64.zip
 else zip -q -9 synneu-android-arm64.zip synneu.apk && rm synneu.apk; fi)
ls -l "$out/app-arm64-v8a-release.apk" "$out/synneu-android-arm64.zip"
