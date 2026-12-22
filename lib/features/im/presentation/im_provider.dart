import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../data/matrix_service.dart';
import '../data/voice_call_service.dart';

/// Matrix 客户端（全局单例，App 启动时恢复登录并开始同步）
final matrixServiceProvider = ChangeNotifierProvider<MatrixService>((ref) {
  final svc = MatrixService();
  svc.restore();
  ref.onDispose(svc.dispose);
  return svc;
});

/// 语音通话（全局单例：离开通话页面后通话仍可继续）
final voiceCallServiceProvider = ChangeNotifierProvider<VoiceCallService>((ref) {
  final svc = VoiceCallService();
  ref.onDispose(svc.dispose);
  return svc;
});

/// 服务器默认地址：打包时由 servers/scripts/build-apk.sh 根据环境变量 SYNNEU_SERVER_HOST 注入
/// （IPv4、IPv6 或域名），未注入时用局域网地址。登录页可以手动修改。
const defaultHomeserver = String.fromEnvironment('SYNNEU_HOMESERVER', defaultValue: 'http://192.168.3.7:50000');
const defaultRtcAuth = String.fromEnvironment('SYNNEU_RTC_AUTH', defaultValue: 'http://192.168.3.7:50001');

/// 默认测试账号：构建时用 --dart-define 注入（见 servers/README.md），不写进代码仓库。
/// 未注入时登录页不显示“使用测试账号”。
const testUser = String.fromEnvironment('SYNNEU_TEST_USER');
const testPassword = String.fromEnvironment('SYNNEU_TEST_PASSWORD');

/// 内置的 AI 联系人（localpart → 显示名、说明）
const aiContacts = [
  ('qwen', '千问', '本地 Ollama 模型，文字聊天'),
  ('claude', 'Claude', 'Anthropic Claude，需要服务端配置 API key'),
  ('voice', '语音助手', '实时语音通话（打电话给它）'),
  ('mac', 'Mac mini', '操作 Mac 的终端和应用（文字/语音）'),
];
