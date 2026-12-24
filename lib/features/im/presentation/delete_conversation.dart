import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../domain/im_models.dart';
import 'im_provider.dart';

/// 确认后删除会话，返回是否已删除。
Future<bool> confirmDeleteConversation(BuildContext context, WidgetRef ref, ImRoom room) async {
  final mx = ref.read(matrixServiceProvider);
  final call = ref.read(voiceCallServiceProvider);
  final messenger = ScaffoldMessenger.of(context);
  final title = mx.titleOf(room);
  final isGroup = mx.peerOf(room) == null;

  if (call.inCall && mx.conversationRooms(room.roomId).any((r) => r.roomId == call.matrixRoomId)) {
    messenger.showSnackBar(const SnackBar(content: Text('正在通话，请先挂断再删除')));
    return false;
  }
  final ok = await showDialog<bool>(
    context: context,
    builder: (ctx) => AlertDialog(
      title: Text('删除和“$title”的会话？'),
      content: Text(isGroup
          ? '你会退出这个群组，并且看不到以前的聊天记录。其他成员不受影响。'
          : '你会看不到以前的聊天记录，无法恢复。对方仍保留记录；再次聊天时从空白开始。'),
      actions: [
        TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('取消')),
        FilledButton(
          style: FilledButton.styleFrom(
            backgroundColor: Theme.of(ctx).colorScheme.error,
            foregroundColor: Theme.of(ctx).colorScheme.onError,
          ),
          onPressed: () => Navigator.pop(ctx, true),
          child: const Text('删除'),
        ),
      ],
    ),
  );
  if (ok != true) return false;
  try {
    await mx.deleteConversation(room.roomId);
    return true;
  } catch (e) {
    messenger.showSnackBar(SnackBar(content: Text('删除失败：$e')));
    return false;
  }
}
