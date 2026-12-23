import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_markdown/flutter_markdown.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:intl/intl.dart';

import '../data/matrix_service.dart';
import '../domain/im_models.dart';
import 'delete_conversation.dart';
import 'im_provider.dart';
import 'start_call.dart';
import 'voice_call_page.dart';

/// 聊天页面：消息时间线 + 输入框 + 语音通话入口。
class ImRoomPage extends ConsumerStatefulWidget {
  final String roomId;
  const ImRoomPage({super.key, required this.roomId});

  @override
  ConsumerState<ImRoomPage> createState() => _ImRoomPageState();
}

class _ImRoomPageState extends ConsumerState<ImRoomPage> {
  final _input = TextEditingController();
  final _scroll = ScrollController();
  bool _loadingHistory = false;

  @override
  void initState() {
    super.initState();
    _scroll.addListener(_onScroll);
    WidgetsBinding.instance.addPostFrameCallback((_) => _loadHistory());
  }

  @override
  void dispose() {
    _input.dispose();
    _scroll.dispose();
    super.dispose();
  }

  // 列表是倒序的（reverse: true），滚动到“顶部”= maxScrollExtent
  void _onScroll() {
    if (_scroll.position.pixels > _scroll.position.maxScrollExtent - 200) _loadHistory();
  }

  Future<void> _loadHistory() async {
    if (_loadingHistory) return;
    _loadingHistory = true;
    try {
      await ref.read(matrixServiceProvider).loadHistory(widget.roomId);
    } catch (_) {
    } finally {
      _loadingHistory = false;
    }
  }

  Future<void> _send() async {
    final text = _input.text.trim();
    if (text.isEmpty) return;
    _input.clear();
    try {
      await ref.read(matrixServiceProvider).sendText(widget.roomId, text);
    } catch (e) {
      if (mounted) ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('发送失败：$e')));
    }
  }

  Future<void> _call() async {
    final mx = ref.read(matrixServiceProvider);
    final room = mx.primaryRoom(widget.roomId);
    final peer = room == null ? null : mx.peerOf(room);
    if (peer != null) return startCall(context, ref, peer, roomId: room!.roomId);
    // 群组：语音助手加入
    final call = ref.read(voiceCallServiceProvider);
    if (!call.inCall) {
      final mode = await pickCallMode(context);
      if (mode == null || !mounted) return;
      await ensureBackgroundAllowed(context);
      if (!mounted) return;
      call.start(mx.sessionForCall, roomId: mx.primaryRoom(widget.roomId)?.roomId ?? widget.roomId, mode: mode);
    }
    if (mounted) context.push('/im/call');
  }

  Future<void> _inviteMember() async {
    final mx = ref.read(matrixServiceProvider);
    final ctrl = TextEditingController();
    final user = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('邀请成员'),
        content: TextField(
          controller: ctrl,
          autofocus: true,
          decoration: const InputDecoration(hintText: '例如 qwen、claude 或 @alice:synneu.io'),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx), child: const Text('取消')),
          FilledButton(onPressed: () => Navigator.pop(ctx, ctrl.text.trim()), child: const Text('邀请')),
        ],
      ),
    );
    if (user == null || user.isEmpty) return;
    try {
      await mx.invite(mx.primaryRoom(widget.roomId)?.roomId ?? widget.roomId, mx.normalizeUserId(user));
      if (mounted) ScaffoldMessenger.of(context).showSnackBar(const SnackBar(content: Text('已邀请')));
    } catch (e) {
      if (mounted) ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('邀请失败：$e')));
    }
  }

  @override
  Widget build(BuildContext context) {
    final mx = ref.watch(matrixServiceProvider);
    final room = mx.primaryRoom(widget.roomId);
    if (room == null) {
      if (mx.state == ImConnState.online) {
        return Scaffold(appBar: AppBar(), body: const Center(child: Text('会话已删除')));
      }
      return Scaffold(appBar: AppBar(), body: const Center(child: CircularProgressIndicator()));
    }
    final msgs = mx.messagesOf(widget.roomId).reversed.toList();
    final isGroup = mx.peerOf(room) == null;
    final aiTyping = msgs.isNotEmpty && msgs.first.isStreaming;

    return Scaffold(
      appBar: AppBar(
        title: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Text(mx.titleOf(room), maxLines: 1, overflow: TextOverflow.ellipsis),
          if (isGroup) Text('${room.members.length} 位成员', style: Theme.of(context).textTheme.bodySmall),
        ]),
        actions: [
          IconButton(icon: const Icon(Icons.call_outlined), tooltip: isGroup ? '语音通话（语音助手会加入）' : '语音通话', onPressed: _call),
          PopupMenuButton<String>(
            onSelected: (v) async {
              if (v == 'invite') await _inviteMember();
              if (v == 'members') _showMembers(room);
              if (v == 'delete' && context.mounted) {
                final deleted = await confirmDeleteConversation(context, ref, room);
                if (deleted && context.mounted) context.pop();
              }
            },
            itemBuilder: (_) => const [
              PopupMenuItem(value: 'invite', child: Text('邀请成员')),
              PopupMenuItem(value: 'members', child: Text('成员列表')),
              PopupMenuItem(value: 'delete', child: Text('删除会话')),
            ],
          ),
        ],
      ),
      body: Column(
        children: [
          Expanded(
            child: ListView.builder(
              controller: _scroll,
              reverse: true,
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
              itemCount: msgs.length,
              itemBuilder: (_, i) {
                final m = msgs[i];
                final prev = i + 1 < msgs.length ? msgs[i + 1] : null;
                final showSender = isGroup && m.sender != mx.myUserId && prev?.sender != m.sender;
                return _MessageBubble(
                  msg: m,
                  mine: m.sender == mx.myUserId,
                  senderName: showSender ? mx.displayNameOf(room.roomId, m.sender) : null,
                  imageUrl: m.isImage ? mx.mediaHttpUrl(m.mediaUrl) : null,
                  imageHeaders: mx.mediaHeaders,
                );
              },
            ),
          ),
          if (aiTyping)
            const Padding(
              padding: EdgeInsets.only(left: 16, bottom: 4),
              child: Align(alignment: Alignment.centerLeft, child: Text('AI 正在输入…', style: TextStyle(fontSize: 12))),
            ),
          _Composer(controller: _input, onSend: _send, hint: isGroup ? '发消息（@qwen 让 AI 回复）' : '发消息'),
        ],
      ),
    );
  }

  void _showMembers(ImRoom room) {
    showModalBottomSheet(
      context: context,
      showDragHandle: true,
      builder: (_) => ListView(
        shrinkWrap: true,
        children: [
          for (final e in room.members.entries)
            ListTile(leading: const Icon(Icons.person_outline), title: Text(e.value), subtitle: Text(e.key)),
        ],
      ),
    );
  }
}

class _MessageBubble extends StatelessWidget {
  final ImMessage msg;
  final bool mine;
  final String? senderName;
  final String? imageUrl;
  final Map<String, String> imageHeaders;
  const _MessageBubble({
    required this.msg,
    required this.mine,
    this.senderName,
    this.imageUrl,
    this.imageHeaders = const {},
  });

  Widget _image(BuildContext context) {
    final img = Image.network(
      imageUrl!,
      headers: imageHeaders,
      fit: BoxFit.contain,
      loadingBuilder: (_, child, progress) =>
          progress == null ? child : const SizedBox(height: 120, child: Center(child: CircularProgressIndicator())),
      errorBuilder: (_, e, __) => Text('图片加载失败：${msg.body}'),
    );
    return GestureDetector(
      onTap: () => showDialog(
        context: context,
        builder: (_) => Dialog.fullscreen(
          child: Stack(children: [
            Positioned.fill(child: InteractiveViewer(maxScale: 5, child: Image.network(imageUrl!, headers: imageHeaders))),
            Positioned(top: 8, right: 8, child: IconButton.filled(onPressed: () => Navigator.pop(context), icon: const Icon(Icons.close))),
          ]),
        ),
      ),
      child: ClipRRect(borderRadius: BorderRadius.circular(10), child: img),
    );
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;

    // 语音通话的文字记录 / 系统通知：居中的小字
    if (msg.isVoiceTranscript || msg.msgtype == 'm.notice') {
      return Padding(
        padding: const EdgeInsets.symmetric(vertical: 2),
        child: Text(
          msg.body,
          textAlign: msg.isVoiceTranscript ? TextAlign.left : TextAlign.center,
          style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant),
        ),
      );
    }

    final bubble = Container(
      constraints: BoxConstraints(maxWidth: MediaQuery.of(context).size.width * 0.78),
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      decoration: BoxDecoration(
        color: mine ? cs.primaryContainer : cs.surfaceContainerHighest,
        borderRadius: BorderRadius.circular(14),
      ),
      child: imageUrl != null
          ? _image(context)
          : mine
              ? SelectableText(msg.body)
              : MarkdownBody(data: msg.body, selectable: true, shrinkWrap: true),
    );

    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 3),
      child: Column(
        crossAxisAlignment: mine ? CrossAxisAlignment.end : CrossAxisAlignment.start,
        children: [
          if (senderName != null)
            Padding(
              padding: const EdgeInsets.only(left: 4, bottom: 2),
              child: Text(senderName!, style: TextStyle(fontSize: 12, color: cs.primary)),
            ),
          GestureDetector(
            onLongPress: () {
              Clipboard.setData(ClipboardData(text: msg.body));
              ScaffoldMessenger.of(context).showSnackBar(const SnackBar(content: Text('已复制')));
            },
            child: Opacity(opacity: msg.pending ? 0.6 : 1, child: bubble),
          ),
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 4, vertical: 1),
            child: Text(DateFormat.Hm().format(msg.time), style: TextStyle(fontSize: 10, color: cs.outline)),
          ),
        ],
      ),
    );
  }
}

class _Composer extends StatelessWidget {
  final TextEditingController controller;
  final VoidCallback onSend;
  final String hint;
  const _Composer({required this.controller, required this.onSend, required this.hint});

  @override
  Widget build(BuildContext context) {
    return SafeArea(
      top: false,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(8, 4, 8, 8),
        child: Row(children: [
          Expanded(
            child: TextField(
              controller: controller,
              minLines: 1,
              maxLines: 5,
              textInputAction: TextInputAction.send,
              onSubmitted: (_) => onSend(),
              decoration: InputDecoration(
                hintText: hint,
                isDense: true,
                border: OutlineInputBorder(borderRadius: BorderRadius.circular(20)),
              ),
            ),
          ),
          const SizedBox(width: 6),
          IconButton.filled(onPressed: onSend, icon: const Icon(Icons.send)),
        ]),
      ),
    );
  }
}
