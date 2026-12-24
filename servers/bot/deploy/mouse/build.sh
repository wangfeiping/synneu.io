#!/usr/bin/env bash
# 编译并安装 ~/Applications/Synneu Mouse.app（由 install-macos.sh 调用）。源码没变就不重新编译：重新编译后要重新授权
set -euo pipefail
cd "$(dirname "$0")"
APP="$HOME/Applications/Synneu Mouse.app"
SUM=$(shasum -a 256 mouse.c | cut -d' ' -f1)
[[ $(cat "$APP/Contents/Resources/source" 2>/dev/null) == "$SUM" ]] && exit 0
command -v clang >/dev/null && xcode-select -p >/dev/null 2>&1 || { echo "  ✘ 没有编译工具（xcode-select --install），@mac 不能操作鼠标"; exit 0; }
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
clang -O2 -Wall mouse.c -framework ApplicationServices -o "$APP/Contents/MacOS/mouse"
cat > "$APP/Contents/Info.plist" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>io.synneu.mouse</string>
  <key>CFBundleName</key><string>Synneu Mouse</string>
  <key>CFBundleExecutable</key><string>mouse</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSUIElement</key><true/>
</dict></plist>
P
echo "$SUM" > "$APP/Contents/Resources/source"
codesign --force --sign - --identifier io.synneu.mouse "$APP"
echo "  已编译 Synneu Mouse：请在“系统设置 → 隐私与安全 → 系统与App保护覆盖”（旧版叫“辅助功能”）里允许它"
