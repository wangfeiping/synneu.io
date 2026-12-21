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

/// 服务器默认地址（servers/ 部署在局域网中的那台机器）
const defaultHomeserver = 'http://192.168.3.7:8008';
const defaultRtcAuth = 'http://192.168.3.7:8090';

/// 内置的 AI 联系人（localpart → 显示名、说明）
const aiContacts = [
  ('qwen', '千问', '本地 Ollama 模型，文字聊天'),
  ('claude', 'Claude', 'Anthropic Claude，需要服务端配置 API key'),
  ('voice', '语音助手', '实时语音通话（打电话给它）'),
];
