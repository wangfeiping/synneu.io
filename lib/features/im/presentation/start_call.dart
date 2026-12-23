import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../data/matrix_service.dart';
import 'im_provider.dart';
import 'voice_call_page.dart';

/// 给某个用户打电话（真人或 AI），成功后进入通话页面。
/// [roomId]：已经在某个会话里拨打时传入；没有语音端的 AI 由语音助手在这个会话里接听。
Future<void> startCall(BuildContext context, WidgetRef ref, String userId, {String? roomId}) async {
  final mx = ref.read(matrixServiceProvider);
  final voice = ref.read(voiceCallServiceProvider);
  if (voice.inCall) {
    context.push('/im/call');
    return;
  }
  try {
    final contact = await ref.read(contactsServiceProvider).find(userId);
    if (contact == null) throw MatrixException(404, 'M_NOT_FOUND', '服务器上没有这个用户，或账号已停用');
    if (!context.mounted) return;
    if (contact.isAi) {
      final mode = await pickCallMode(context);
      if (mode == null || !context.mounted) return;
      await ensureBackgroundAllowed(context);
      // 通话记录写入和它的会话
      final room = roomId ?? await mx.openDirectChat(userId);
      voice.start(mx.sessionForCall, roomId: room, mode: mode);
    } else {
      await ensureBackgroundAllowed(context);
      await ref.read(personCallServiceProvider).call(userId, contact.name);
    }
    if (context.mounted) context.push('/im/call');
  } catch (e) {
    if (context.mounted) ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('无法发起通话：$e')));
  }
}
