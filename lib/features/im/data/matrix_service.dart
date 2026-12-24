import 'dart:async';
import 'dart:convert';
import 'dart:io' show HandshakeException, SocketException;
import 'dart:math';

import 'package:crypto/crypto.dart';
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
/// - 房间不开端到端加密（链路用 HTTPS 加密，见 private_ca.dart）；
/// - AI 账号就是普通 Matrix 用户，私聊即回复，群聊被 @ 才回复；
/// - AI 的流式输出通过“编辑消息”（m.replace）实现，这里合并编辑后显示最新内容。
class MatrixService extends ChangeNotifier {
  static const _prefsKey = 'im_session';

  final LanFallback? _lan;
  bool _onLan = false; // 正在使用局域网备用地址
  Future<bool>? _selecting;

  /// 打包时的默认地址
  final String _defaultHomeserver, _defaultRtcAuth;

  MatrixService({LanFallback? lan, String homeserver = '', String rtcAuthUrl = ''})
      : _lan = lan,
        _defaultHomeserver = homeserver,
        _defaultRtcAuth = rtcAuthUrl;

  ImSession? _session;
  ImConnState _state = ImConnState.loggedOut;
  String? _error;
  final Map<String, ImRoom> _rooms = {};
  // m.direct 账户数据：对方用户 ID → 私聊房间 ID 列表（Matrix 标准，Element 等客户端通用）
  Map<String, List<String>> _direct = {};
  // 已退出的房间：退出前发出的 /sync 可能晚到，忽略其中的旧数据，避免会话重新出现
  final Set<String> _left = {};
  // 正在打开的私聊：连点两次也只建一个房间
  final Map<String, Future<String>> _opening = {};
  final Set<String> _autoJoining = {};
  final _callEvents = StreamController<ImCallEvent>.broadcast(sync: true);
  String? _since;
  http.Client? _syncClient;
  int _syncGeneration = 0;
  int _txn = DateTime.now().millisecondsSinceEpoch;

  ImSession? get session => _session;

  /// 真人通话的呼叫、接听、挂断等（收到的和自己发出的）
  Stream<ImCallEvent> get callEvents => _callEvents.stream;

  /// 地址换成当前可用线路的会话
  ImSession? get activeSession => _withLan(_onLan);

  ImSession? _withLan(bool lan) {
    final s = _session;
    if (s == null || !lan) return s;
    return ImSession(
      homeserver: _lan!.homeserver,
      rtcAuthUrl: _lan.rtcAuthUrl,
      userId: s.userId,
      accessToken: s.accessToken,
      deviceId: s.deviceId,
    );
  }

  /// 打电话用的线路：在家里优先走局域网 IPv4，不受手机丢失 IPv6 的影响
  Future<ImSession?> sessionForCall() async {
    final s = _session;
    if (s == null || !_hasFallback) return s;
    final lan = await _verifyLan(limit: const Duration(milliseconds: 1500));
    return _session == null ? null : _withLan(lan);
  }

  String get _base => activeSession!.homeserver;
  ImConnState get state => _state;
  String? get error => _error;
  String get myUserId => _session?.userId ?? '';

  /// 会话列表，按最近活跃排序。和同一个人的多个房间合并成一个会话，只列出主房间。
  List<ImRoom> get rooms {
    final byPeer = <String, List<ImRoom>>{};
    final result = <(ImRoom, DateTime)>[];
    for (final r in _rooms.values.where((r) => !r.invited)) {
      final peer = peerOf(r);
      if (peer == null) {
        result.add((r, r.lastActive));
      } else {
        byPeer.putIfAbsent(peer, () => []).add(r);
      }
    }
    byPeer.forEach((peer, list) {
      final last = list.map((r) => r.lastActive).reduce((a, b) => a.isAfter(b) ? a : b);
      result.add((_primary(peer, list), last));
    });
    result.sort((a, b) => b.$2.compareTo(a.$2));
    return [for (final (r, _) in result) r];
  }

  List<ImRoom> get invites =>
      _rooms.values.where((r) => r.invited && !_autoJoining.contains(r.roomId)).toList();

  ImRoom? room(String roomId) => _rooms[roomId];

  /// 两个人的会话返回对方的用户 ID，群组返回 null
  String? peerOf(ImRoom r) => r.directPeer(myUserId, normalizeUserId('voice'));

  /// 会话标题：两个人的会话显示对方名字，群组显示群名
  String titleOf(ImRoom r) {
    final peer = peerOf(r);
    if (peer == null) return r.displayName(myUserId);
    return r.members[peer] ?? r.invitedMembers[peer] ?? r.leftMembers[peer] ?? _localpart(peer);
  }

  /// 一个会话包含的全部房间，主房间在最前
  List<ImRoom> conversationRooms(String roomId) {
    final r = _rooms[roomId];
    if (r == null) return const [];
    final peer = r.invited ? null : peerOf(r);
    if (peer == null) return [r];
    return _roomsWith(peer);
  }

  /// 会话的主房间：发消息、打电话都用它
  ImRoom? primaryRoom(String roomId) => conversationRooms(roomId).firstOrNull;

  /// 会话的全部消息（合并各房间，按时间排序；发送中的排在最后）
  List<ImMessage> messagesOf(String roomId) {
    final list = conversationRooms(roomId);
    if (list.length <= 1) return list.firstOrNull?.messages ?? const [];
    final all = [for (final r in list) ...r.messages];
    // List.sort 不稳定：时间相同时按原顺序
    final order = {for (final (i, m) in all.indexed) m: i};
    all.sort((a, b) {
      if (a.pending != b.pending) return a.pending ? 1 : -1;
      final c = a.time.compareTo(b.time);
      return c != 0 ? c : order[a]!.compareTo(order[b]!);
    });
    return all;
  }

  List<ImRoom> _roomsWith(String peer) => _rooms.values.where((r) => !r.invited && peerOf(r) == peer).toList()
    ..sort((a, b) => _comparePrimary(peer, a, b));

  ImRoom _primary(String peer, List<ImRoom> list) =>
      list.reduce((a, b) => _comparePrimary(peer, a, b) <= 0 ? a : b);

  /// 主房间：对方还在的优先，其次是最早建的。双方的 App 按同一规则会选中同一个房间。
  static int _comparePrimary(String peer, ImRoom a, ImRoom b) {
    int rank(ImRoom r) => r.members.containsKey(peer) ? 0 : (r.invitedMembers.containsKey(peer) ? 1 : 2);
    var c = rank(a).compareTo(rank(b));
    if (c != 0) return c;
    if (a.createdAt != b.createdAt) {
      if (a.createdAt == null) return 1;
      if (b.createdAt == null) return -1;
      c = a.createdAt!.compareTo(b.createdAt!);
    }
    return c != 0 ? c : a.roomId.compareTo(b.roomId);
  }

  // ── 会话 ───────────────────────────────────────────────────────

  /// App 启动时调用：恢复上次登录
  Future<void> restore() async {
    if (_session != null) return;
    final prefs = await SharedPreferences.getInstance();
    final raw = prefs.getString(_prefsKey);
    if (raw == null) return;
    try {
      final saved = ImSession.fromJson(jsonDecode(raw) as Map<String, dynamic>);
      _session = _upgraded(saved);
      if (!identical(_session, saved)) await prefs.setString(_prefsKey, jsonEncode(_session!.toJson()));
      _startSync();
    } catch (_) {
      await prefs.remove(_prefsKey);
    }
  }

  /// 以前用明文 HTTP 登录的同一台服务器：改用现在默认的 HTTPS 地址，不用重新登录
  ImSession _upgraded(ImSession s) {
    final old = Uri.tryParse(s.homeserver), now = Uri.tryParse(_defaultHomeserver);
    if (old == null || now == null || old.scheme != 'http' || now.scheme != 'https') return s;
    final lanHost = _lan == null ? null : Uri.parse(_lan.homeserver).host;
    if (old.host != now.host && old.host != lanHost) return s;
    return ImSession(
      homeserver: _defaultHomeserver,
      rtcAuthUrl: _defaultRtcAuth,
      userId: s.userId,
      accessToken: s.accessToken,
      deviceId: s.deviceId,
    );
  }

  Future<void> login({
    required String homeserver,
    required String rtcAuthUrl,
    required String username,
    required String password,
  }) async {
    final hs = _trimUrl(homeserver);
    Future<http.Response> post(String base) => http
        .post(
          Uri.parse('$base/_matrix/client/v3/login'),
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({
            'type': 'm.login.password',
            'identifier': {'type': 'm.id.user', 'user': username.trim()},
            'password': password,
            'initial_device_display_name': 'Synneu App',
          }),
        )
        .timeout(const Duration(seconds: 15));
    // 默认地址不通时先核对局域网地址，避免等到登录请求超时
    final lan = _lan;
    final onLan = lan != null && hs == lan.primaryHomeserver && !await _reachable(hs) && await _verifyLan();
    http.Response res;
    try {
      res = await post(onLan ? lan.homeserver : hs);
    } catch (e) {
      throw MatrixException(0, 'M_CONNECTION', describeError(e));
    }
    final j = _decode(res);
    _session = ImSession(
      homeserver: hs,
      rtcAuthUrl: _trimUrl(rtcAuthUrl),
      userId: j['user_id'] as String,
      accessToken: j['access_token'] as String,
      deviceId: j['device_id'] as String? ?? '',
    );
    _onLan = onLan;
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_prefsKey, jsonEncode(_session!.toJson()));
    _startSync();
  }

  Future<void> logout() async {
    final s = activeSession;
    _stopSync();
    _session = null;
    _onLan = false;
    _rooms.clear();
    _direct = {};
    _left.clear();
    _opening.clear();
    _autoJoining.clear();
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
    _state = ImConnState.connecting;
    notifyListeners();
    _restartSync();
  }

  void _restartSync() {
    _stopSync();
    final gen = ++_syncGeneration;
    _syncClient = http.Client();
    _syncLoop(gen);
  }

  /// 网络正在变化：可能已经离开家里的局域网，重新核对之前不再使用局域网地址
  void networkChanging() => _onLan = false;

  /// 立即重连（网络变化、回到前台时调用），不等退避时间；旧连接可能已经失效，直接丢弃
  Future<void> reconnect() async {
    if (_session == null) return;
    await _selectEndpoint();
    if (_session != null) _restartSync();
  }

  // ── 线路选择 ───────────────────────────────────────────────────

  bool get _hasFallback => _lan != null && _session?.homeserver == _lan.primaryHomeserver;

  /// 默认地址能通就用它，否则核对身份后用局域网地址。返回线路是否改变。
  Future<bool> _selectEndpoint() =>
      _selecting ??= _doSelectEndpoint().whenComplete(() {
        _selecting = null;
      });

  Future<bool> _doSelectEndpoint() async {
    if (!_hasFallback) return false;
    final before = _onLan;
    final lan = _verifyLan(); // 同时检查，少等一会儿
    _onLan = !await _reachable(_lan!.primaryHomeserver) && await lan;
    return _onLan != before;
  }

  Future<bool> _reachable(String base) async {
    try {
      await http.get(Uri.parse('$base/health')).timeout(const Duration(seconds: 4));
      return true;
    } catch (_) {
      return false;
    }
  }

  /// 用随机数核对局域网地址上确实是自己的服务器（rtc-auth 的 /v1/identity）
  Future<bool> _verifyLan({Duration limit = const Duration(seconds: 4)}) async {
    final rnd = Random.secure();
    final nonce = [for (var i = 0; i < 16; i++) rnd.nextInt(256).toRadixString(16).padLeft(2, '0')].join();
    try {
      final res = await http
          .get(Uri.parse('${_lan!.rtcAuthUrl}/v1/identity?nonce=$nonce'))
          .timeout(limit);
      final proof = Hmac(sha256, utf8.encode(_lan.identityKey)).convert(utf8.encode('synneu-identity:$nonce'));
      return res.statusCode == 200 && (jsonDecode(res.body) as Map)['proof'] == '$proof';
    } catch (_) {
      return false;
    }
  }

  /// 给用户看的连接错误（不带冗长的请求地址）
  static String describeError(Object e) {
    if (e is TimeoutException) return '服务器没有响应';
    if (e is HandshakeException || '$e'.contains('CERTIFICATE_VERIFY_FAILED')) {
      return '服务器证书不受信任（App 和服务器的证书不匹配，或不是自己的服务器）';
    }
    final s = '$e';
    if (s.contains('errno = 101')) return '当前网络到不了服务器（手机没有可用的 IPv6）';
    return s.replaceFirst(RegExp(r',? uri=.*$', dotAll: true), '');
  }

  void _stopSync() {
    _syncGeneration++;
    _syncClient?.close();
    _syncClient = null;
  }

  Future<void> _syncLoop(int gen) async {
    var backoff = 1;
    // IPv6 有地址但实际不通时，直接请求要等到超时；先花最多几秒选好线路
    if (_since == null && !_onLan) await _selectEndpoint();
    while (gen == _syncGeneration && _session != null) {
      try {
        // 每一轮都重新核对：手机可能已经换到别的局域网
        if (_onLan && !await _verifyLan()) {
          await _selectEndpoint();
          if (gen != _syncGeneration) return;
        }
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
        final uri = Uri.parse('$_base/_matrix/client/v3/sync')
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
        _joinDirectInvites();
        notifyListeners();
        backoff = 1;
      } catch (e) {
        if (gen != _syncGeneration) return;
        if (e is! MatrixException && await _selectEndpoint()) continue; // 换了线路，马上重试
        if (gen != _syncGeneration) return;
        _state = ImConnState.error;
        _error = '连接中断，正在自动重连：${describeError(e)}';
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
      _left.remove(roomId);
      final events = (data['invite_state']?['events'] as List?) ?? [];
      for (final e in events) {
        _applyState(r, e as Map<String, dynamic>);
      }
    });

    (rooms['join'] as Map<String, dynamic>? ?? {}).forEach((roomId, data) {
      if (_left.contains(roomId)) return;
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
        if (ev['type'] == _callEventType) _emitCallEvent(r, ev);
      }
    });

    (rooms['leave'] as Map<String, dynamic>? ?? {}).forEach((roomId, _) {
      _rooms.remove(roomId);
      _left.remove(roomId);
    });
  }

  static const _callEventType = 'io.synneu.call';

  void _emitCallEvent(ImRoom r, Map<String, dynamic> e) {
    final c = e['content'] as Map<String, dynamic>? ?? {};
    final id = c['call_id'], action = c['action'];
    if (id is! String || action is! String) return;
    // 优先用服务器算好的时长：手机时间可能不准
    final age = (e['unsigned'] as Map?)?['age'] as int? ??
        DateTime.now().millisecondsSinceEpoch - ((e['origin_server_ts'] as int?) ?? 0);
    _callEvents.add(ImCallEvent(
      roomId: r.roomId,
      sender: e['sender'] as String,
      callId: id,
      action: action,
      busy: c['busy'] == true,
      age: Duration(milliseconds: age),
    ));
  }

  Future<void> sendCallEvent(String roomId, String callId, String action, {bool busy = false}) =>
      _put('/_matrix/client/v3/rooms/${_enc(roomId)}/send/$_callEventType/syn${_txn++}',
          {'call_id': callId, 'action': action, if (busy) 'busy': true});

  /// 系统说明类消息（通话记录）
  Future<void> sendNotice(String roomId, String text) =>
      _put('/_matrix/client/v3/rooms/${_enc(roomId)}/send/m.room.message/syn${_txn++}',
          {'msgtype': 'm.notice', 'body': text});

  void _applyState(ImRoom r, Map<String, dynamic> e) {
    final content = e['content'] as Map<String, dynamic>? ?? {};
    switch (e['type']) {
      case 'm.room.create':
        r.createdAt = e['origin_server_ts'] as int?;
      case 'm.room.name':
        r.name = content['name'] as String?;
      case 'm.room.member':
        final uid = e['state_key'] as String;
        final old = r.members.remove(uid) ?? r.invitedMembers.remove(uid) ?? r.leftMembers.remove(uid);
        r.invitedMembers.remove(uid);
        r.leftMembers.remove(uid);
        final name = (content['displayname'] as String?) ?? old ?? _localpart(uid);
        if (content['membership'] == 'join') {
          r.members[uid] = name;
        } else if (content['membership'] == 'invite') {
          r.invitedMembers[uid] = name;
          if (uid == myUserId) {
            r.inviter = e['sender'] as String?;
            r.invitedAsDirect = content['is_direct'] == true;
          }
        } else {
          r.leftMembers[uid] = name;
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

  /// 加载更早的历史消息（会话包含多个房间时一起加载）
  Future<void> loadHistory(String roomId) =>
      Future.wait([for (final r in conversationRooms(roomId)) _loadRoomHistory(r)]);

  Future<void> _loadRoomHistory(ImRoom r) async {
    final roomId = r.roomId;
    if (r.historyLoaded || r.prevBatch == null) return;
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
    final r = primaryRoom(roomId);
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
      // 对方删除过会话：重新邀请，消息才能送到
      final peer = peerOf(r);
      if (peer != null && r.leftMembers.containsKey(peer)) await invite(r.roomId, peer);
      final content = <String, dynamic>{'msgtype': 'm.text', 'body': text};
      // 群聊中提到了某个成员：带上 m.mentions，方便 AI 判断是否需要回复
      final mentioned = r.members.entries
          .where((m) => m.key != myUserId &&
              (text.contains(m.key) || text.contains('@${m.value}') || text.contains('@${_localpart(m.key)}')))
          .map((m) => m.key)
          .toList();
      if (mentioned.isNotEmpty) content['m.mentions'] = {'user_ids': mentioned};
      await _put('/_matrix/client/v3/rooms/${_enc(r.roomId)}/send/m.room.message/$txnId', content);
    } catch (e) {
      r.messages.remove(local);
      notifyListeners();
      rethrow;
    }
  }

  /// 与某个用户（人或 AI）的私聊：两个人之间始终只有一个会话，已有则复用，没有才新建
  Future<String> openDirectChat(String userId) {
    if (userId == myUserId) throw MatrixException(400, 'M_INVALID_PARAM', '不能和自己聊天');
    return _opening[userId] ??= _openDirectChat(userId).whenComplete(() {
      _opening.remove(userId); // 不能写成 =>：返回的正是这个 Future，会等待自己而卡死
    });
  }

  Future<String> _openDirectChat(String userId) async {
    await _waitFirstSync();
    final existing = _roomsWith(userId).firstOrNull;
    if (existing != null) {
      if (!existing.leftMembers.containsKey(userId)) return existing.roomId;
      try {
        await invite(existing.roomId, userId); // 对方删除过会话：请回原来的房间
        return existing.roomId;
      } on MatrixException catch (_) {
        // 没有权限再邀请：新建一个，仍合并显示在同一个会话里
      }
    }
    // 对方已经发来私聊邀请：直接加入
    for (final r in _rooms.values.toList()) {
      if (r.invited && r.invitedAsDirect && r.inviter == userId) {
        await join(r.roomId);
        return r.roomId;
      }
    }
    final j = await _post('/_matrix/client/v3/createRoom', {
      'is_direct': true,
      'invite': [userId],
      'preset': 'trusted_private_chat',
    });
    final roomId = j['room_id'] as String;
    final r = _rooms.putIfAbsent(roomId, () => ImRoom(roomId));
    if (!r.members.containsKey(userId)) r.invitedMembers.putIfAbsent(userId, () => _localpart(userId));
    r.members.putIfAbsent(myUserId, () => _localpart(myUserId));
    _direct = {
      ..._direct,
      userId: [roomId, ...?_direct[userId]],
    };
    notifyListeners();
    await _saveDirect();
    return roomId;
  }

  /// 还没同步过房间列表时不知道有没有旧会话，必须先等同步完成，否则会重复建房
  Future<void> _waitFirstSync() async {
    final end = DateTime.now().add(const Duration(seconds: 15));
    while (_since == null) {
      if (_session == null || DateTime.now().isAfter(end)) {
        throw MatrixException(0, 'M_NOT_READY', '还没有连接上服务器，请稍后再试');
      }
      await Future.delayed(const Duration(milliseconds: 100));
    }
  }

  /// 有人发起私聊或来电：自动加入。测试阶段不需要加好友；以后要加好友时在这里拦
  void _joinDirectInvites() {
    for (final r in _rooms.values.toList()) {
      if (!r.invited || !r.invitedAsDirect || !_autoJoining.add(r.roomId)) continue;
      join(r.roomId).catchError((_) {}).whenComplete(() {
        _autoJoining.remove(r.roomId); // 失败时仍显示为普通邀请
        notifyListeners();
      });
    }
  }

  Future<void> _saveDirect() async {
    try {
      await _put('/_matrix/client/v3/user/${_enc(myUserId)}/account_data/m.direct', _direct);
    } catch (_) {}
  }

  /// 新建群组（多人多 AI）。只邀请一个人时就是两个人的会话，直接打开已有的。
  Future<String> createGroup(String name, List<String> invitees) async {
    final others = {...invitees}..remove(myUserId);
    if (others.length == 1) return openDirectChat(others.first);
    final j = await _post('/_matrix/client/v3/createRoom', {
      'name': name,
      'invite': others.toList(),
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
    _left.remove(roomId);
    _rooms[roomId]?.invited = false;
    notifyListeners();
  }

  /// 退出房间（也用于拒绝邀请），并让服务器不再向本账号提供它的记录
  Future<void> leave(String roomId) async {
    try {
      await _post('/_matrix/client/v3/rooms/${_enc(roomId)}/leave', {});
    } on MatrixException catch (e) {
      if (e.status != 403 && e.status != 404) rethrow; // 403/404：已经不在房间里
    }
    _left.add(roomId);
    _rooms.remove(roomId);
    notifyListeners();
    try {
      await _post('/_matrix/client/v3/rooms/${_enc(roomId)}/forget', {});
    } catch (_) {} // 已经退出，不影响使用
  }

  /// 删除会话：退出它包含的全部房间。只影响自己，对方仍保留聊天记录。
  Future<void> deleteConversation(String roomId) async {
    final ids = [for (final r in conversationRooms(roomId)) r.roomId];
    try {
      await Future.wait([for (final id in ids) leave(id)]);
    } finally {
      final gone = ids.where((id) => !_rooms.containsKey(id)).toSet();
      if (_direct.values.any((l) => l.any(gone.contains))) {
        _direct = {
          for (final MapEntry(:key, :value) in _direct.entries)
            if (value.any((id) => !gone.contains(id))) key: value.where((id) => !gone.contains(id)).toList(),
        };
        await _saveDirect();
      }
    }
  }

  /// 把用户输入的 "qwen" / "@qwen" / "@qwen:synneu.io" 补全为完整用户 ID
  String normalizeUserId(String input) {
    var s = input.trim().toLowerCase();
    if (!s.startsWith('@')) s = '@$s';
    if (!s.contains(':')) s = '$s:${_session?.serverName ?? ''}';
    return s;
  }

  /// mxc://server/id → 带鉴权的下载地址（Synapse 新版要求 authenticated media）
  String? mediaHttpUrl(String? mxc) {
    if (mxc == null || !mxc.startsWith('mxc://') || _session == null) return null;
    return '$_base/_matrix/client/v1/media/download/${mxc.substring(6)}';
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
      Uri.parse('$_base$path').replace(queryParameters: q);

  Future<Map<String, dynamic>> _get(String path, [Map<String, String>? q]) =>
      _request(() => http.get(_uri(path, q), headers: _authHeaders));

  Future<Map<String, dynamic>> _post(String path, Map<String, dynamic> body) =>
      _request(() => http.post(_uri(path), headers: _authHeaders, body: jsonEncode(body)), repeatable: false);

  Future<Map<String, dynamic>> _put(String path, Map<String, dynamic> body) =>
      _request(() => http.put(_uri(path), headers: _authHeaders, body: jsonEncode(body)));

  /// 连接失败时换线路重试一次。[repeatable]=false 的请求只在确定没有发出去时重试，避免重复执行（如重复建房）
  Future<Map<String, dynamic>> _request(Future<http.Response> Function() send, {bool repeatable = true}) async {
    const limit = Duration(seconds: 20);
    try {
      return _decode(await send().timeout(limit));
    } on MatrixException {
      rethrow;
    } catch (e) {
      final neverSent = e is SocketException && const {101, 111, 113}.contains(e.osError?.errorCode);
      if ((repeatable || neverSent) && await _selectEndpoint() && _session != null) {
        return _decode(await send().timeout(limit));
      }
      throw MatrixException(0, 'M_CONNECTION', describeError(e));
    }
  }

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
    // 没写协议时：HTTPS 端口（50010 / 50011）用 https
    if (!s.startsWith('http')) s = '${RegExp(r':5001\d$').hasMatch(s) ? 'https' : 'http'}://$s';
    return s;
  }

  @override
  void dispose() {
    _stopSync();
    _callEvents.close();
    super.dispose();
  }
}
