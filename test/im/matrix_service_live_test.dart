// MatrixService 连真实服务器的测试（默认跳过）。
//
// 需要先部署 servers/，然后：
//   SYNNEU_HS=http://192.168.3.7:50000 SYNNEU_USER=test SYNNEU_PASS=xxx \
//     flutter test test/im/matrix_service_live_test.dart
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:synneu_io/features/im/data/matrix_service.dart';

void main() {
  final env = Platform.environment;
  final hs = env['SYNNEU_HS'];
  final user = env['SYNNEU_USER'];
  final pass = env['SYNNEU_PASS'];
  final skip = (hs == null || user == null || pass == null) ? '未设置 SYNNEU_HS/SYNNEU_USER/SYNNEU_PASS' : null;

  Future<void> waitFor(bool Function() cond, {int seconds = 60}) async {
    final end = DateTime.now().add(Duration(seconds: seconds));
    while (!cond()) {
      if (DateTime.now().isAfter(end)) throw TimeoutException();
      await Future.delayed(const Duration(milliseconds: 300));
    }
  }

  test('登录 → 和千问私聊 → 收到流式回复 → 会话复用 → 删除', () async {
    SharedPreferences.setMockInitialValues({});
    final mx = MatrixService();
    await mx.login(homeserver: hs!, rtcAuthUrl: '', username: user!, password: pass!);
    await waitFor(() => mx.state == ImConnState.online);

    final qwen = mx.normalizeUserId('qwen');
    final existed = mx.rooms.any((r) => mx.peerOf(r) == qwen);
    final roomId = await mx.openDirectChat(qwen);
    await waitFor(() => mx.room(roomId)!.members.containsKey(qwen));

    await mx.sendText(roomId, '只回答一个数字：2+3=?');
    await waitFor(
      () => mx.room(roomId)!.messages.any((m) => m.sender == qwen && !m.isStreaming && m.body.contains('5')),
      seconds: 120,
    );
    final reply = mx.room(roomId)!.messages.lastWhere((m) => m.sender == qwen);
    // ignore: avoid_print
    print('千问回复：${reply.body}');

    // 本地回显已被服务器事件替换
    expect(mx.room(roomId)!.messages.where((m) => m.pending), isEmpty);
    // 再次打开私聊复用同一个房间；每个人只有一个会话
    expect(await mx.openDirectChat(qwen), roomId);
    final peers = mx.rooms.map(mx.peerOf).whereType<String>().toList();
    expect(peers.toSet().length, peers.length);

    // 删除会话：同步之后也不再出现。原本就有的会话是用户自己的，不动
    if (!existed) {
      await mx.deleteConversation(roomId);
      await Future.delayed(const Duration(seconds: 3));
      expect(mx.rooms.any((r) => mx.peerOf(r) == qwen), isFalse);
    }
    // ignore: avoid_print
    print('会话：${mx.rooms.map((r) => '${mx.titleOf(r)}(${mx.conversationRooms(r.roomId).length} 个房间)').join('，')}');
    await mx.logout();
    expect(mx.state, ImConnState.loggedOut);
  }, skip: skip, timeout: const Timeout(Duration(minutes: 3)));
}

class TimeoutException implements Exception {}
