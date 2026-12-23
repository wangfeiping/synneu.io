import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../domain/im_models.dart';
import 'im_provider.dart';
import 'start_call.dart';

/// 联系人：服务器上的全部用户（真人和 AI），可搜索。点名字聊天，点电话图标直接通话。
class ContactsPage extends ConsumerStatefulWidget {
  const ContactsPage({super.key});
  @override
  ConsumerState<ContactsPage> createState() => _ContactsPageState();
}

class _ContactsPageState extends ConsumerState<ContactsPage> {
  final _query = TextEditingController();
  Timer? _debounce;
  int _gen = 0;
  List<ImContact>? _items;
  String? _error;
  bool _opening = false;

  @override
  void initState() {
    super.initState();
    _search();
  }

  @override
  void dispose() {
    _debounce?.cancel();
    _query.dispose();
    super.dispose();
  }

  void _onChanged(String _) {
    setState(() {}); // 更新清除按钮
    _debounce?.cancel();
    _debounce = Timer(const Duration(milliseconds: 250), _search);
  }

  Future<void> _search() async {
    final gen = ++_gen;
    try {
      final list = await ref.read(contactsServiceProvider).search(_query.text);
      if (!mounted || gen != _gen) return; // 已经输入了新的搜索词
      setState(() {
        _items = list;
        _error = null;
      });
    } catch (e) {
      if (mounted && gen == _gen) setState(() => _error = '$e');
    }
  }

  Future<void> _open(Future<String> Function() openRoom) async {
    if (_opening) return;
    _opening = true;
    try {
      final roomId = await openRoom();
      if (mounted) context.pushReplacement('/im/room/${Uri.encodeComponent(roomId)}');
    } catch (e) {
      if (mounted) ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('创建失败：$e')));
    } finally {
      _opening = false;
    }
  }

  Future<void> _newGroup() async {
    final mx = ref.read(matrixServiceProvider);
    final name = await _ask('群组名称', '');
    if (name == null || name.isEmpty || !mounted) return;
    final members = await _ask('邀请成员（逗号分隔）', '例如 qwen, claude, alice');
    if (members == null || !mounted) return;
    final ids = members.split(RegExp(r'[,，\s]+')).where((s) => s.isNotEmpty).map(mx.normalizeUserId).toList();
    await _open(() => mx.createGroup(name, ids));
  }

  Future<String?> _ask(String title, String hint) {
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

  @override
  Widget build(BuildContext context) {
    final items = _items;
    final ai = items?.where((c) => c.isAi).toList() ?? const [];
    final people = items?.where((c) => !c.isAi).toList() ?? const [];
    return Scaffold(
      appBar: AppBar(title: const Text('联系人')),
      body: Column(
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(16, 8, 16, 8),
            child: TextField(
              controller: _query,
              onChanged: _onChanged,
              textInputAction: TextInputAction.search,
              decoration: InputDecoration(
                hintText: '搜索名字或用户 ID',
                prefixIcon: const Icon(Icons.search),
                suffixIcon: _query.text.isEmpty
                    ? null
                    : IconButton(
                        icon: const Icon(Icons.clear),
                        tooltip: '清除',
                        onPressed: () {
                          _query.clear();
                          _onChanged('');
                        },
                      ),
              ),
            ),
          ),
          if (_error != null)
            ListTile(
              leading: const Icon(Icons.error_outline),
              title: const Text('联系人加载失败'),
              subtitle: Text(_error!),
              trailing: TextButton(onPressed: _search, child: const Text('重试')),
            ),
          Expanded(
            child: items == null
                ? (_error == null ? const Center(child: CircularProgressIndicator()) : const SizedBox())
                : ListView(
                    children: [
                      if (_query.text.isEmpty)
                        ListTile(
                          leading: const CircleAvatar(child: Icon(Icons.group_add_outlined)),
                          title: const Text('新建群组'),
                          subtitle: const Text('可以邀请多个人和多个 AI'),
                          onTap: _newGroup,
                        ),
                      if (people.isNotEmpty) const ListTile(dense: true, title: Text('用户')),
                      for (final c in people) _tile(c),
                      if (ai.isNotEmpty) const ListTile(dense: true, title: Text('AI')),
                      for (final c in ai) _tile(c),
                      if (items.isEmpty) const ListTile(title: Text('没有找到用户', textAlign: TextAlign.center)),
                    ],
                  ),
          ),
        ],
      ),
    );
  }

  Widget _tile(ImContact c) => ListTile(
        leading: CircleAvatar(child: Text(c.name.characters.first.toUpperCase())),
        title: Text(c.name),
        subtitle: Text(c.about.isEmpty ? '@${c.localpart}' : '@${c.localpart} · ${c.about}'),
        onTap: () => _open(() => ref.read(matrixServiceProvider).openDirectChat(c.userId)),
        trailing: c.canCall
            ? IconButton(
                icon: const Icon(Icons.call_outlined),
                tooltip: '和${c.name}通话',
                onPressed: () => startCall(context, ref, c.userId),
              )
            : null,
      );
}
