import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../data/connection_keeper.dart';
import '../data/contacts_service.dart';
import '../data/matrix_service.dart';
import '../data/person_call_service.dart';
import '../data/voice_call_service.dart';
import '../domain/im_models.dart';

/// Matrix 客户端（全局单例，App 启动时恢复登录并开始同步）
final matrixServiceProvider = ChangeNotifierProvider<MatrixService>((ref) {
  final svc = MatrixService(lan: _lanFallback, homeserver: defaultHomeserver, rtcAuthUrl: defaultRtcAuth);
  svc.restore();
  return svc;
});

/// 登录期间保持连接（锁屏保活、换网重连）
final connectionKeeperProvider =
    ChangeNotifierProvider<ConnectionKeeper>((ref) => ConnectionKeeper(ref.read(matrixServiceProvider),
        onNetworkChanged: () => ref.read(voiceCallServiceProvider).updateServer()));

/// 语音通话（全局单例：离开通话页面后通话仍可继续）
final voiceCallServiceProvider = ChangeNotifierProvider<VoiceCallService>((ref) {
  final svc = VoiceCallService();
  return svc;
});

/// 真人之间的通话：呼叫、来电响铃
final personCallServiceProvider = ChangeNotifierProvider<PersonCallService>(
    (ref) => PersonCallService(ref.read(matrixServiceProvider), ref.read(voiceCallServiceProvider)));

/// 联系人（服务器上的用户名单）
final contactsServiceProvider =
    Provider<ContactsService>((ref) => ContactsService(ref.read(matrixServiceProvider).sessionForCall));

/// 服务器默认地址：打包时由 servers/scripts/build-apk.sh 根据环境变量 SYNNEU_SERVER_HOST 注入
/// （IPv4、IPv6 或域名），未注入时用局域网地址。登录页可以手动修改。
const defaultHomeserver = String.fromEnvironment('SYNNEU_HOMESERVER', defaultValue: 'http://192.168.3.7:50000');
const defaultRtcAuth = String.fromEnvironment('SYNNEU_RTC_AUTH', defaultValue: 'http://192.168.3.7:50001');

/// 局域网备用地址和核对服务器身份的密钥：打包时由 build-apk.sh 注入，默认地址就是局域网地址时没有
const _lanHomeserver = String.fromEnvironment('SYNNEU_LAN_HOMESERVER');
const _identityKey = String.fromEnvironment('SYNNEU_IDENTITY_KEY');
const _lanFallback = _lanHomeserver == '' || _identityKey == ''
    ? null
    : LanFallback(
        primaryHomeserver: defaultHomeserver,
        homeserver: _lanHomeserver,
        rtcAuthUrl: String.fromEnvironment('SYNNEU_LAN_RTC_AUTH'),
        identityKey: _identityKey,
      );

/// 默认测试账号：构建时用 --dart-define 注入（见 servers/README.md），不写进代码仓库。
/// 未注入时登录页不显示“使用测试账号”。
const testUser = String.fromEnvironment('SYNNEU_TEST_USER');
const testPassword = String.fromEnvironment('SYNNEU_TEST_PASSWORD');
