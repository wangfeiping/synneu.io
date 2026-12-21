import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';

import '../domain/im_models.dart';

enum ImConnState { loggedOut, connecting, online, error }

class MatrixException implements Exception {
  final int status;
  final String errcode;
  final String message;
  MatrixException(this.status, this.errcode, this.message);
  @override
  String toString() => message.isNotEmpty ? message : '$errcode ($status)';
}

/// 极简 Matrix 客户端：直接调用 Client-Server API。
///
/// 第一阶段的约定（见 servers/README.md）：
/// - 房间不开端到端加密（链路安全靠局域网/VPN，以后加 HTTPS）；
/// - AI 账号就是普通 Matrix 用户，私聊即回复，群聊被 @ 才回复；
/// - AI 的流式输出通过“编辑消息”（m.replace）实现，这里合并编辑后显示最新内容。
class MatrixService extends ChangeNotifier {
  static const _prefsKey = 'im_session';

  ImSession? _session;
  ImConnState _state = ImConnState.loggedOut;
  String? _error;
  final Map<String, ImRoom> _rooms = {};
  // m.direct 账户数据：对方用户 ID → 私聊房间 ID 列表（Matrix 标准，Element 等客户端通用）
  Map<String, List<String>> _direct = {};
  String? _since;
  http.Client? _syncClient;
  int _syncGeneration = 0;
  int _txn = DateTime.now().millisecondsSinceEpoch;

  ImSession? get session => _session;
  ImConnState get state => _state;
  String? get error => _error;
  String get myUserId => _session?.userId ?? '';

  /// 已加入的房间，按最近活跃排序
  List<ImRoom> get rooms {
    final list = _rooms.values.where((r) => !r.invited).toList()
      ..sort((a, b) => b.lastActive.compareTo(a.lastActive));
    return list;
  }

  List<ImRoom> get invites => _rooms.values.where((r) => r.invited).toList();

  ImRoom? room(String roomId) => _rooms[roomId];

  // ── 会话 ───────────────────────────────────────────────────────

  /// App 启动时调用：恢复上次登录
  Future<void> restore() async {
    if (_session != null) return;
    final prefs = await SharedPreferences.getInstance();
    final raw = prefs.getString(_prefsKey);
    if (raw == null) return;
    try {
      _session = ImSession.fromJson(jsonDecode(raw) as Map<String, dynamic>);
      _startSync();
    } catch (_) {
      await prefs.remove(_prefsKey);
    }
  }

  Future<void> login({
    required String homeserver,
    required String rtcAuthUrl,
    required String username,
    required String password,
  }) async {
    final hs = _trimUrl(homeserver);
    final res = await http
        .post(
          Uri.parse('$hs/_matrix/client/v3/login'),
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({
            'type': 'm.login.password',
            'identifier': {'type': 'm.id.user', 'user': username.trim()},
            'password': password,
            'initial_device_display_name': 'Synneu App',
          }),
        )
        .timeout(const Duration(seconds: 15));
    final j = _decode(res);
    _session = ImSession(
      homeserver: hs,
      rtcAuthUrl: _trimUrl(rtcAuthUrl),
      userId: j['user_id'] as String,
      accessToken: j['access_token'] as String,
      deviceId: j['device_id'] as String? ?? '',
    );
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_prefsKey, jsonEncode(_session!.toJson()));
    _startSync();
  }

  Future<void> logout() async {
    final s = _session;
    _stopSync();
    _session = null;
    _rooms.clear();
    _direct = {};
    _since = null;
    _state = ImConnState.loggedOut;
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove(_prefsKey);
    notifyListeners();
    if (s != null) {
      try {
        await http.post(Uri.parse('${s.homeserver}/_matrix/client/v3/logout'),
            headers: {'Authorization': 'Bearer ${s.accessToken}'});
      } catch (_) {}
    }
  }

  // ── 同步循环 ───────────────────────────────────────────────────

  void _startSync() {
    _stopSync();
    final gen = ++_syncGeneration;
    _syncClient = http.Client();
    _state = ImConnState.connecting;
    notifyListeners();
    _syncLoop(gen);
  }

  void _stopSync() {
    _syncGeneration++;
    _syncClient?.close();
    _syncClient = null;
  }

  Future<void> _syncLoop(int gen) async {
    var backoff = 1;
    while (gen == _syncGeneration && _session != null) {
      try {
        final params = <String, String>{
          'timeout': _since == null ? '0' : '30000',
          'filter': jsonEncode({
            'room': {
              'timeline': {'limit': 30},
              'state': {'lazy_load_members': false},
            },
          }),
          if (_since != null) 'since': _since!,
        };
        final uri = Uri.parse('${_session!.homeserver}/_matrix/client/v3/sync')
            .replace(queryParameters: params);
        final res = await _syncClient!
            .get(uri, headers: _authHeaders)
            .timeout(const Duration(seconds: 45));
        if (gen != _syncGeneration) return;
        if (res.statusCode == 401) {
          _error = '登录已失效，请重新登录';
          await logout();
          return;
        }
        final j = _decode(res);
        _applySync(j);
        _since = j['next_batch'] as String;
        if (_state != ImConnState.online || _error != null) {
          _state = ImConnState.online;
          _error = null;
        }
        notifyListeners();
        backoff = 1;
      } catch (e) {
        if (gen != _syncGeneration) return;
        _state = ImConnState.error;
        _error = '连接失败：$e';
        notifyListeners();
        await Future.delayed(Duration(seconds: backoff));
        backoff = (backoff * 2).clamp(1, 30);
      }
    }
  }

  void _applySync(Map<String, dynamic> j) {
    for (final e in (j['account_data']?['events'] as List?) ?? []) {
      if (e['type'] == 'm.direct') {
        _direct = (e['content'] as Map<String, dynamic>)
            .map((k, v) => MapEntry(k, (v as List).cast<String>()));
      }
    }
    final rooms = j['rooms'] as Map<String, dynamic>? ?? {};

    (rooms['invite'] as Map<String, dynamic>? ?? {}).forEach((roomId, data) {
      final r = _rooms.putIfAbsent(roomId, () => ImRoom(roomId, invited: true));
      r.invited = true;
      final events = (data['invite_state']?['events'] as List?) ?? [];
      for (final e in events) {
        _applyState(r, e as Map<String, dynamic>);
      }
    });

    (rooms['join'] as Map<String, dynamic>? ?? {}).forEach((roomId, data) {
      final r = _rooms.putIfAbsent(roomId, () => ImRoom(roomId));
      r.invited = false;
      for (final e in (data['state']?['events'] as List?) ?? []) {
        _applyState(r, e as Map<String, dynamic>);
      }
      final timeline = data['timeline'] as Map<String, dynamic>? ?? {};
      if (r.prevBatch == null || timeline['limited'] == true) {
        r.prevBatch = timeline['prev_batch'] as String?;
      }
      for (final e in (timeline['events'] as List?) ?? []) {
        final ev = e as Map<String, dynamic>;
        if (ev.containsKey('state_key')) _applyState(r, ev);
        _applyTimelineEvent(r, ev, append: true);
      }
    });

    (rooms['leave'] as Map<String, dynamic>? ?? {}).forEach((roomId, _) {
      _rooms.remove(roomId);
    });
  }

  void _applyState(ImRoom r, Map<String, dynamic> e) {
    final content = e['content'] as Map<String, dynamic>? ?? {};
    switch (e['type']) {
      case 'm.room.name':
        r.name = content['name'] as String?;
      case 'm.room.member':
        final uid = e['state_key'] as String;
        final name = (content['displayname'] as String?) ?? _localpart(uid);
        r.members.remove(uid);
        r.invitedMembers.remove(uid);
        if (content['membership'] == 'join') {
          r.members[uid] = name;
        } else if (content['membership'] == 'invite') {
          r.invitedMembers[uid] = name;
        }
    }
  }

  /// 处理一条时间线事件。append=true：新消息追加在末尾；false：历史消息插入开头。
  void _applyTimelineEvent(ImRoom r, Map<String, dynamic> e, {required bool append}) {
    if (e['type'] != 'm.room.message') return;
    final content = e['content'] as Map<String, dynamic>? ?? {};
    final relates = content['m.relates_to'] as Map<String, dynamic>?;

    // 编辑（AI 流式输出）：更新原消息内容
    if (relates?['rel_type'] == 'm.replace') {
      final target = relates!['event_id'];
      final newBody = (content['m.new_content'] as Map?)?['body'] as String?;
      if (newBody == null) return;
      for (final m in r.messages) {
        if (m.eventId == target) {
          // 历史翻页时旧的编辑可能晚于新的编辑到达：只接受追加方向的更新
          if (append || m.body.endsWith('▍')) m.body = newBody;
          return;
        }
      }
      return;
    }

    final eventId = e['event_id'] as String;
    if (r.messages.any((m) => m.eventId == eventId)) return;

    // 本地回显：用服务器的事件替换“发送中”的消息
    final txnId = (e['unsigned'] as Map?)?['transaction_id'] as String?;
    if (txnId != null) {
      r.messages.removeWhere((m) => m.pending && m.eventId == 'local:$txnId');
    }

    final msg = ImMessage(
      eventId: eventId,
      sender: e['sender'] as String,
      body: (content['body'] as String?) ?? '',
      msgtype: (content['msgtype'] as String?) ?? 'm.text',
      time: DateTime.fromMillisecondsSinceEpoch((e['origin_server_ts'] as int?) ?? 0),
      isVoiceTranscript: content['io.synneu.voice_transcript'] == true,
      mediaUrl: content['url'] as String?,
    );
    if (append) {
      r.messages.add(msg);
    } else {
      r.messages.insert(0, msg);
    }
  }

  // ── 操作 ───────────────────────────────────────────────────────

  /// 加载更早的历史消息
  Future<void> loadHistory(String roomId) async {
    final r = _rooms[roomId];
    if (r == null || r.historyLoaded || r.prevBatch == null) return;
    final j = await _get('/_matrix/client/v3/rooms/${_enc(roomId)}/messages',
        {'dir': 'b', 'limit': '40', 'from': r.prevBatch!});
    final chunk = (j['chunk'] as List?) ?? [];
    // chunk 按时间倒序：先处理原消息（逆序插入开头），再应用编辑
    final events = chunk.cast<Map<String, dynamic>>();
    for (final e in events) {
      final c = e['content'] as Map<String, dynamic>? ?? {};
      if ((c['m.relates_to'] as Map?)?['rel_type'] != 'm.replace') {
        _applyTimelineEvent(r, e, append: false);
      }
    }
    for (final e in events.reversed) {
      final c = e['content'] as Map<String, dynamic>? ?? {};
      if ((c['m.relates_to'] as Map?)?['rel_type'] == 'm.replace') {
        _applyTimelineEvent(r, e, append: true);
      }
    }
    r.prevBatch = j['end'] as String?;
    if (r.prevBatch == null || chunk.isEmpty) r.historyLoaded = true;
    notifyListeners();
  }

  Future<void> sendText(String roomId, String text) async {
    final r = _rooms[roomId];
    if (r == null || text.trim().isEmpty) return;
    final txnId = 'syn${_txn++}';
    final local = ImMessage(
      eventId: 'local:$txnId',
      sender: myUserId,
      body: text,
      msgtype: 'm.text',
      time: DateTime.now(),
      pending: true,
    );
    r.messages.add(local);
    notifyListeners();
    try {
      final content = <String, dynamic>{'msgtype': 'm.text', 'body': text};
      // 群聊中提到了某个成员：带上 m.mentions，方便 AI 判断是否需要回复
      final mentioned = r.members.entries
          .where((m) => m.key != myUserId &&
              (text.contains(m.key) || text.contains('@${m.value}') || text.contains('@${_localpart(m.key)}')))
          .map((m) => m.key)
          .toList();
      if (mentioned.isNotEmpty) content['m.mentions'] = {'user_ids': mentioned};
      await _put('/_matrix/client/v3/rooms/${_enc(roomId)}/send/m.room.message/$txnId', content);
    } catch (e) {
      r.messages.remove(local);
      notifyListeners();
      rethrow;
    }
  }

  /// 与某个用户（人或 AI）的私聊：已有则复用，没有则新建
  Future<String> openDirectChat(String userId) async {
    for (final roomId in _direct[userId] ?? const <String>[]) {
      final r = _rooms[roomId];
      if (r != null && !r.invited) return roomId;
    }
    final j = await _post('/_matrix/client/v3/createRoom', {
      'is_direct': true,
      'invite': [userId],
      'preset': 'trusted_private_chat',
    });
    final roomId = j['room_id'] as String;
    final r = _rooms.putIfAbsent(roomId, () => ImRoom(roomId));
    r.members[myUserId] = _localpart(myUserId);
    r.invitedMembers[userId] = _localpart(userId);
    _direct = {
      ..._direct,
      userId: [roomId, ...?_direct[userId]],
    };
    notifyListeners();
    try {
      await _put('/_matrix/client/v3/user/${_enc(myUserId)}/account_data/m.direct', _direct);
    } catch (_) {}
    return roomId;
  }

  /// 新建群组（多人多 AI）
  Future<String> createGroup(String name, List<String> invitees) async {
    final j = await _post('/_matrix/client/v3/createRoom', {
      'name': name,
      'invite': invitees,
      'preset': 'private_chat',
    });
    final roomId = j['room_id'] as String;
    _rooms.putIfAbsent(roomId, () => ImRoom(roomId)).name = name;
    notifyListeners();
    return roomId;
  }

  Future<void> invite(String roomId, String userId) =>
      _post('/_matrix/client/v3/rooms/${_enc(roomId)}/invite', {'user_id': userId});

  Future<void> join(String roomId) async {
    await _post('/_matrix/client/v3/join/${_enc(roomId)}', {});
    _rooms[roomId]?.invited = false;
    notifyListeners();
  }

  Future<void> leave(String roomId) async {
    await _post('/_matrix/client/v3/rooms/${_enc(roomId)}/leave', {});
    _rooms.remove(roomId);
    notifyListeners();
  }

  /// 把用户输入的 "qwen" / "@qwen" / "@qwen:synneu.io" 补全为完整用户 ID
  String normalizeUserId(String input) {
    var s = input.trim();
    if (!s.startsWith('@')) s = '@$s';
    if (!s.contains(':')) s = '$s:${_session?.serverName ?? ''}';
    return s;
  }

  /// mxc://server/id → 带鉴权的下载地址（Synapse 新版要求 authenticated media）
  String? mediaHttpUrl(String? mxc) {
    if (mxc == null || !mxc.startsWith('mxc://') || _session == null) return null;
    return '${_session!.homeserver}/_matrix/client/v1/media/download/${mxc.substring(6)}';
  }

  Map<String, String> get mediaHeaders => {'Authorization': 'Bearer ${_session?.accessToken ?? ''}'};

  String displayNameOf(String roomId, String userId) =>
      _rooms[roomId]?.members[userId] ?? _localpart(userId);

  // ── HTTP ───────────────────────────────────────────────────────

  Map<String, String> get _authHeaders => {
        'Authorization': 'Bearer ${_session?.accessToken ?? ''}',
        'Content-Type': 'application/json',
      };

  Uri _uri(String path, [Map<String, String>? q]) =>
      Uri.parse('${_session!.homeserver}$path').replace(queryParameters: q);

  Future<Map<String, dynamic>> _get(String path, [Map<String, String>? q]) async =>
      _decode(await http.get(_uri(path, q), headers: _authHeaders).timeout(const Duration(seconds: 20)));

  Future<Map<String, dynamic>> _post(String path, Map<String, dynamic> body) async => _decode(
      await http.post(_uri(path), headers: _authHeaders, body: jsonEncode(body)).timeout(const Duration(seconds: 20)));

  Future<Map<String, dynamic>> _put(String path, Map<String, dynamic> body) async => _decode(
      await http.put(_uri(path), headers: _authHeaders, body: jsonEncode(body)).timeout(const Duration(seconds: 20)));

  static Map<String, dynamic> _decode(http.Response res) {
    Map<String, dynamic> j;
    try {
      j = jsonDecode(utf8.decode(res.bodyBytes)) as Map<String, dynamic>;
    } catch (_) {
      throw MatrixException(res.statusCode, 'M_UNKNOWN', 'HTTP ${res.statusCode}');
    }
    if (res.statusCode >= 400) {
      throw MatrixException(res.statusCode, j['errcode'] as String? ?? 'M_UNKNOWN', j['error'] as String? ?? '');
    }
    return j;
  }

  static String _enc(String s) => Uri.encodeComponent(s);
  static String _localpart(String uid) => uid.split(':').first.replaceFirst('@', '');
  static String _trimUrl(String u) {
    var s = u.trim();
    while (s.endsWith('/')) {
      s = s.substring(0, s.length - 1);
    }
    if (!s.startsWith('http')) s = 'http://$s';
    return s;
  }

  @override
  void dispose() {
    _stopSync();
    super.dispose();
  }
}
