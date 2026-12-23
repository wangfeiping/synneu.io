import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:intl/intl.dart';

import '../data/matrix_service.dart';
import '../domain/im_models.dart';
import 'delete_conversation.dart';
import 'im_provider.dart';
import 'voice_call_page.dart';

/// 私有通信网络首页：未登录显示登录表单，已登录显示会话列表。
class ImHomePage extends ConsumerWidget {
  const ImHomePage({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final mx = ref.watch(matrixServiceProvider);
    ref.watch(connectionKeeperProvider); // 登录后开始保活
    if (mx.session == null) return const _LoginView();
    return _RoomListView(mx: mx);
  }
}

// ── 登录 ─────────────────────────────────────────────────────────────

class _LoginView extends ConsumerStatefulWidget {
  const _LoginView();
  @override
  ConsumerState<_LoginView> createState() => _LoginViewState();
}

class _LoginViewState extends ConsumerState<_LoginView> {
  final _hs = TextEditingController(text: defaultHomeserver);
  final _rtc = TextEditingController(text: defaultRtcAuth);
  final _user = TextEditingController(text: testUser);
  final _pass = TextEditingController(text: testPassword);
  bool _busy = false;
  String? _error;

  Future<void> _login() async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await ref.read(matrixServiceProvider).login(
            homeserver: _hs.text,
            rtcAuthUrl: _rtc.text,
            username: _user.text,
            password: _pass.text,
          );
    } catch (e) {
      setState(() => _error = '登录失败：$e');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final err = ref.watch(matrixServiceProvider.select((s) => s.error));
    return Scaffold(
      appBar: AppBar(title: const Text('私有通信网络')),
      body: ListView(
        padding: const EdgeInsets.all(20),
        children: [
          const Icon(Icons.hub_outlined, size: 56),
          const SizedBox(height: 8),
          const Text('登录 synneu 私有网络（Matrix）', textAlign: TextAlign.center),
          const SizedBox(height: 24),
          TextField(controller: _user, decoration: const InputDecoration(labelText: '用户名', hintText: '例如 me')),
          const SizedBox(height: 12),
          TextField(
            controller: _pass,
            obscureText: true,
            decoration: const InputDecoration(labelText: '密码'),
            onSubmitted: (_) => _login(),
          ),
          const SizedBox(height: 12),
          ExpansionTile(
            title: const Text('服务器地址'),
            tilePadding: EdgeInsets.zero,
            children: [
              TextField(controller: _hs, decoration: const InputDecoration(labelText: 'Matrix 服务器')),
              const SizedBox(height: 12),
              TextField(controller: _rtc, decoration: const InputDecoration(labelText: '语音令牌服务（rtc-auth）')),
              const SizedBox(height: 12),
            ],
          ),
          if (_error != null || err != null)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 8),
              child: Text(_error ?? err!, style: TextStyle(color: Theme.of(context).colorScheme.error)),
            ),
          const SizedBox(height: 12),
          FilledButton(
            onPressed: _busy ? null : _login,
            child: _busy
                ? const SizedBox(width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2))
                : const Text('登录'),
          ),
          if (testUser.isNotEmpty) ...[
            const SizedBox(height: 8),
            TextButton.icon(
              onPressed: _busy
                  ? null
                  : () {
                      _user.text = testUser;
                      _pass.text = testPassword;
                      _login();
                    },
              icon: const Icon(Icons.bug_report_outlined),
              label: Text('使用测试账号（$testUser）登录'),
            ),
          ],
        ],
      ),
    );
  }
}

// ── 会话列表 ───────────────────────────────────────────────────────

class _RoomListView extends ConsumerWidget {
  final MatrixService mx;
  const _RoomListView({required this.mx});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final rooms = mx.rooms;
    final invites = mx.invites;
    final call = ref.watch(voiceCallServiceProvider);

    return Scaffold(
      appBar: AppBar(
        title: Row(children: [
          const Text('私有通信网络'),
          const SizedBox(width: 8),
          _ConnDot(state: mx.state),
        ]),
        actions: [
          IconButton(
            icon: const Icon(Icons.call_outlined),
            tooltip: '和语音助手通话',
            onPressed: () => _callVoiceAssistant(context, ref),
          ),
          PopupMenuButton<String>(
            onSelected: (v) async {
              if (v == 'logout') await mx.logout();
              if (v == 'keepAlive') {
                final keeper = ref.read(connectionKeeperProvider);
                await keeper.setEnabled(!keeper.enabled);
              }
              if (v == 'background' && context.mounted) await ensureBackgroundAllowed(context, force: true);
            },
            itemBuilder: (_) => [
              PopupMenuItem(enabled: false, child: Text(mx.myUserId)),
              const PopupMenuItem(
                enabled: false,
                child: Text('版本 ${String.fromEnvironment('SYNNEU_BUILD', defaultValue: 'dev')}',
                    style: TextStyle(fontSize: 12)),
              ),
              CheckedPopupMenuItem(
                value: 'keepAlive',
                checked: ref.read(connectionKeeperProvider).enabled,
                child: const Text('锁屏后保持连接'),
              ),
              const PopupMenuItem(value: 'background', child: Text('后台运行设置')),
              const PopupMenuItem(value: 'logout', child: Text('退出登录')),
            ],
          ),
        ],
      ),
      body: Column(
        children: [
          if (call.inCall)
            MaterialBanner(
              content: const Text('通话进行中'),
              leading: const Icon(Icons.graphic_eq),
              actions: [TextButton(onPressed: () => context.push('/im/call'), child: const Text('返回通话'))],
            ),
          if (mx.state == ImConnState.error && mx.error != null)
            Container(
              width: double.infinity,
              color: Theme.of(context).colorScheme.errorContainer,
              padding: const EdgeInsets.all(8),
              child: Text(mx.error!, style: const TextStyle(fontSize: 12)),
            ),
          Expanded(
            child: rooms.isEmpty && invites.isEmpty
                ? _EmptyHint(onNew: () => _showNewChat(context, ref))
                : ListView(
                    children: [
                      for (final r in invites) _InviteTile(room: r, mx: mx),
                      for (final r in rooms) _RoomTile(room: r, mx: mx),
                    ],
                  ),
          ),
        ],
      ),
      floatingActionButton: FloatingActionButton(
        onPressed: () => _showNewChat(context, ref),
        tooltip: '新聊天',
        child: const Icon(Icons.edit_outlined),
      ),
    );
  }

  Future<void> _callVoiceAssistant(BuildContext context, WidgetRef ref) async {
    final mx = ref.read(matrixServiceProvider);
    try {
      // 通话记录写入与语音助手的私聊房间
      final mode = await pickCallMode(context);
      if (mode == null || !context.mounted) return;
      await ensureBackgroundAllowed(context);
      final roomId = await mx.openDirectChat(mx.normalizeUserId('voice'));
      ref.read(voiceCallServiceProvider).start(mx.sessionForCall, roomId: roomId, mode: mode);
      if (context.mounted) context.push('/im/call');
    } catch (e) {
      if (context.mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('无法发起通话：$e')));
      }
    }
  }

  void _showNewChat(BuildContext context, WidgetRef ref) {
    showModalBottomSheet(
      context: context,
      showDragHandle: true,
      isScrollControlled: true, // 默认最高只到屏幕的 9/16，放不下全部联系人
      useSafeArea: true,
      builder: (ctx) => _NewChatSheet(parent: context),
    );
  }
}

class _NewChatSheet extends ConsumerWidget {
  final BuildContext parent;
  const _NewChatSheet({required this.parent});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final mx = ref.read(matrixServiceProvider);

    Future<void> openDm(String user) async {
      Navigator.pop(context);
      try {
        final roomId = await mx.openDirectChat(mx.normalizeUserId(user));
        if (parent.mounted) parent.push('/im/room/${Uri.encodeComponent(roomId)}');
      } catch (e) {
        if (parent.mounted) {
          ScaffoldMessenger.of(parent).showSnackBar(SnackBar(content: Text('创建失败：$e')));
        }
      }
    }

    return SafeArea(
      child: SingleChildScrollView(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const ListTile(dense: true, title: Text('和 AI 聊天')),
            for (final (id, name, desc) in aiContacts)
              ListTile(
                leading: CircleAvatar(child: Text(name.characters.first)),
                title: Text(name),
                subtitle: Text('@$id · $desc'),
                onTap: () => openDm(id),
              ),
            const Divider(),
            ListTile(
              leading: const Icon(Icons.person_add_alt),
              title: const Text('和某个用户私聊'),
              onTap: () async {
                final user = await _ask(context, '用户 ID', '例如 alice 或 @alice:synneu.io');
                if (user != null && user.isNotEmpty) await openDm(user);
              },
            ),
            ListTile(
              leading: const Icon(Icons.group_add_outlined),
              title: const Text('新建群组'),
              subtitle: const Text('可以邀请多个人和多个 AI'),
              onTap: () async {
                final name = await _ask(context, '群组名称', '');
                if (name == null || name.isEmpty) return;
                if (!context.mounted) return;
                final members = await _ask(context, '邀请成员（逗号分隔）', '例如 qwen, claude, alice');
                if (!context.mounted) return;
                Navigator.pop(context);
                final ids = (members ?? '')
                    .split(RegExp(r'[,，\s]+'))
                    .where((s) => s.isNotEmpty)
                    .map(mx.normalizeUserId)
                    .toList();
                try {
                  final roomId = await mx.createGroup(name, ids);
                  if (parent.mounted) parent.push('/im/room/${Uri.encodeComponent(roomId)}');
                } catch (e) {
                  if (parent.mounted) {
                    ScaffoldMessenger.of(parent).showSnackBar(SnackBar(content: Text('创建失败：$e')));
                  }
                }
              },
            ),
          ],
        ),
      ),
    );
  }
}

Future<String?> _ask(BuildContext context, String title, String hint) {
  final ctrl = TextEditingController();
  return showDialog<String>(
    context: context,
    builder: (ctx) => AlertDialog(
      title: Text(title),
      content: TextField(controller: ctrl, autofocus: true, decoration: InputDecoration(hintText: hint)),
      actions: [
        TextButton(onPressed: () => Navigator.pop(ctx), child: const Text('取消')),
        FilledButton(onPressed: () => Navigator.pop(ctx, ctrl.text.trim()), child: const Text('确定')),
      ],
    ),
  );
}

class _RoomTile extends ConsumerWidget {
  final ImRoom room;
  final MatrixService mx;
  const _RoomTile({required this.room, required this.mx});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final last = mx.messagesOf(room.roomId).lastOrNull;
    final preview = last == null
        ? ''
        : '${last.sender == mx.myUserId ? '我' : mx.displayNameOf(room.roomId, last.sender)}：${last.body}';
    final cs = Theme.of(context).colorScheme;
    // 左滑或长按删除
    return Dismissible(
      key: ValueKey(room.roomId),
      direction: DismissDirection.endToStart,
      background: Container(
        color: cs.errorContainer,
        alignment: Alignment.centerRight,
        padding: const EdgeInsets.symmetric(horizontal: 20),
        child: Icon(Icons.delete_outline, color: cs.onErrorContainer),
      ),
      // 删除成功后列表会随 MatrixService 刷新，这里始终返回 false，不由 Dismissible 移除
      confirmDismiss: (_) async {
        await confirmDeleteConversation(context, ref, room);
        return false;
      },
      child: ListTile(
        leading: CircleAvatar(child: Icon(mx.peerOf(room) == null ? Icons.groups_outlined : Icons.person_outline)),
        title: Text(mx.titleOf(room), maxLines: 1, overflow: TextOverflow.ellipsis),
        subtitle: Text(preview.replaceAll('\n', ' '), maxLines: 1, overflow: TextOverflow.ellipsis),
        trailing: last == null ? null : Text(_fmtTime(last.time), style: Theme.of(context).textTheme.bodySmall),
        onTap: () => context.push('/im/room/${Uri.encodeComponent(room.roomId)}'),
        onLongPress: () => confirmDeleteConversation(context, ref, room),
      ),
    );
  }
}

class _InviteTile extends StatelessWidget {
  final ImRoom room;
  final MatrixService mx;
  const _InviteTile({required this.room, required this.mx});

  @override
  Widget build(BuildContext context) {
    return ListTile(
      leading: const CircleAvatar(child: Icon(Icons.mail_outline)),
      title: Text(room.displayName(mx.myUserId)),
      subtitle: const Text('邀请你加入'),
      trailing: Row(mainAxisSize: MainAxisSize.min, children: [
        TextButton(onPressed: () => mx.leave(room.roomId), child: const Text('拒绝')),
        FilledButton.tonal(onPressed: () => mx.join(room.roomId), child: const Text('加入')),
      ]),
    );
  }
}

class _EmptyHint extends StatelessWidget {
  final VoidCallback onNew;
  const _EmptyHint({required this.onNew});
  @override
  Widget build(BuildContext context) => Center(
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          const Icon(Icons.forum_outlined, size: 56, color: Colors.grey),
          const SizedBox(height: 12),
          const Text('还没有会话'),
          const SizedBox(height: 12),
          FilledButton.icon(onPressed: onNew, icon: const Icon(Icons.smart_toy_outlined), label: const Text('和 AI 聊天')),
        ]),
      );
}

class _ConnDot extends StatelessWidget {
  final ImConnState state;
  const _ConnDot({required this.state});
  @override
  Widget build(BuildContext context) {
    final color = switch (state) {
      ImConnState.online => Colors.green,
      ImConnState.connecting => Colors.orange,
      ImConnState.error => Colors.red,
      ImConnState.loggedOut => Colors.grey,
    };
    return Container(width: 8, height: 8, decoration: BoxDecoration(color: color, shape: BoxShape.circle));
  }
}

String _fmtTime(DateTime t) {
  final now = DateTime.now();
  if (t.year == now.year && t.month == now.month && t.day == now.day) return DateFormat.Hm().format(t);
  return DateFormat('M/d').format(t);
}
