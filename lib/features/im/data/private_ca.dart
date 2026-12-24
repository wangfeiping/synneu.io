import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';

/// 自己服务器的根证书（servers/scripts/tls.sh 生成，PEM 的 base64），打包时由 build-apk.sh 注入。
const _caBase64 = String.fromEnvironment('SYNNEU_CA_CERT');

/// 信任自己的根证书，在 App 启动、发出任何请求之前调用。
///
/// Dart 不使用 Android 的 network_security_config，要加到默认的 SecurityContext：
/// 文字、通话令牌、LiveKit 信令（WebSocket）都用它。证书和地址仍然照常校验。
void trustPrivateCa([String caBase64 = _caBase64]) {
  if (caBase64.isEmpty) return;
  try {
    SecurityContext.defaultContext.setTrustedCertificatesBytes(base64Decode(caBase64));
  } catch (e) {
    // 证书坏了也要能打开 App；连接时会提示证书不受信任
    debugPrint('private CA: $e');
  }
}
