import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

import '../domain/im_models.dart';
import 'matrix_service.dart';
import 'voice_call_service.dart';

/// 正在响铃的来电
class IncomingCall {
  final String roomId;
  final String callId;
  final String peer;
  final String name;
  const IncomingCall({required this.roomId, required this.callId, required this.peer, required this.name});
}

class _Call {
  final String roomId;
  final String callId;
  final String peer;
  final bool outgoing;
  bool started = false; // 语音部分已经开始连接
  bool invited = false; // 已经通知对方（呼出）
  DateTime? answeredAt;
  bool remoteEnded = false; // 对方拒接或先挂断，不用再通知对方
  String result = '已取消'; // 没接通的原因
  _Call(this.roomId, this.callId, this.peer, {required this.outgoing});
}

/// 真人之间的语音通话：呼叫、响铃、接听、拒接、挂断。
///
/// 双方用两个人的 Matrix 房间里的 io.synneu.call 事件联络（call_id + action），声音走 LiveKit（[VoiceCallService]）：
/// invite 呼叫 → accept 接听 / reject 拒接（busy=true 表示正在通话）/ cancel 取消 → hangup 挂断。
/// 通话结束后由呼叫方在房间里留一条文字记录。
class PersonCallService extends ChangeNotifier {
  static const ringTime = Duration(seconds: 45);
  static const _channel = MethodChannel('io.synneu/incoming_call'); // 响铃通知和锁屏显示，见 IncomingCall.kt

  final MatrixService _mx;
  final VoiceCallService _voice;
  late final StreamSubscription<ImCallEvent> _sub;
  IncomingCall? _incoming;
  _Call? _call;
  Timer? _timer; // 响铃超时
  bool _dialing = false;
  String? _answered;

  PersonCallService(this._mx, this._voice) {
    _sub = _mx.callEvents.listen(_onEvent);
    _voice.addListener(_onVoice);
    _channel.setMethodCallHandler((c) async {
      if (c.method == 'accept') await accept();
      if (c.method == 'reject') await reject();
    });
  }

  IncomingCall? get incoming => _incoming;

  /// 最近一次接听的 call_id：变化时打开通话页面
  String? get answered => _answered;

  /// 已经接听或拨出，还没有结束
  bool get inCall => _call != null;

  bool get _busy => _voice.inCall || _call != null || _incoming != null || _dialing;

  /// 呼叫某人。返回后语音部分在后台继续连接，界面看 [VoiceCallService] 的状态。
  Future<void> call(String userId, String name) async {
    if (_busy) throw MatrixException(0, 'BUSY', '正在通话中');
    _dialing = true;
    final String roomId;
    try {
      roomId = await _mx.openDirectChat(userId);
    } finally {
      _dialing = false;
    }
    if (_busy) throw MatrixException(0, 'BUSY', '正在通话中');
    final c = _call = _Call(roomId, VoiceCallService.newCallId(), userId, outgoing: true);
    unawaited(_dial(c, name));
  }

  Future<void> _dial(_Call c, String name) async {
    await _voice.start(_mx.sessionForCall, roomId: c.roomId, withAgent: false, personName: name, callId: c.callId);
    if (!identical(_call, c)) return; // 没连上，或已经挂断
    try {
      await _mx.sendCallEvent(c.roomId, c.callId, 'invite');
    } catch (e) {
      if (identical(_call, c)) await _voice.hangUp(note: '无法呼叫对方：$e');
      return;
    }
    if (!identical(_call, c)) {
      await _send(c, 'cancel'); // 通知还没发完就挂断了
      return;
    }
    c.invited = true;
    if (c.answeredAt != null) return;
    _timer = Timer(ringTime, () {
      if (!identical(_call, c) || c.answeredAt != null) return;
      c.result = '无人接听';
      _voice.hangUp(note: '对方没有接听');
    });
  }

  Future<void> accept() async {
    final i = _incoming;
    if (i == null) return;
    _stopRinging();
    _call = _Call(i.roomId, i.callId, i.peer, outgoing: false);
    _answered = i.callId;
    notifyListeners();
    unawaited(_send(_call!, 'accept'));
    await _voice.start(_mx.sessionForCall, roomId: i.roomId, withAgent: false, personName: i.name, callId: i.callId);
    await _native('releaseScreen'); // 录音服务要在界面可见时启动，所以接通后才退回锁屏
  }

  Future<void> reject() async {
    final i = _incoming;
    if (i == null) return;
    _stopRinging();
    unawaited(_native('releaseScreen'));
    notifyListeners();
    await _send(_Call(i.roomId, i.callId, i.peer, outgoing: false), 'reject');
  }

  void _onEvent(ImCallEvent e) {
    final i = _incoming;
    final c = _call;
    if (e.sender == _mx.myUserId) {
      // 自己的另一台设备已经接听或拒接
      if (i?.callId == e.callId && (e.action == 'accept' || e.action == 'reject')) _dropIncoming();
      return;
    }
    switch (e.action) {
      case 'invite':
        _onInvite(e);
      case 'accept' when c?.callId == e.callId && c!.outgoing:
        _timer?.cancel();
      case 'reject' when c?.callId == e.callId && c!.outgoing && c.answeredAt == null:
        c.remoteEnded = true;
        c.result = e.busy ? '对方忙' : '已拒绝';
        _voice.hangUp(note: e.busy ? '对方正在通话中' : '对方拒绝了通话');
      case 'cancel' || 'hangup':
        if (i?.callId == e.callId) _dropIncoming();
        if (c?.callId == e.callId) {
          c!.remoteEnded = true;
          _voice.hangUp(note: '对方已挂断');
        }
    }
  }

  void _onInvite(ImCallEvent e) {
    final left = ringTime - e.age;
    final room = _mx.room(e.roomId);
    if (left <= Duration.zero || room == null || _mx.peerOf(room) != e.sender) return;
    if (_incoming?.callId == e.callId || _call?.callId == e.callId) return;
    final c = _call;
    if (c != null && c.outgoing && c.answeredAt == null && c.peer == e.sender) {
      // 两个人同时呼叫对方：双方都改用 call_id 较小的那通
      if (e.callId.compareTo(c.callId) < 0) unawaited(_switchTo(e, c));
      return;
    }
    if (_busy) {
      unawaited(_send(_Call(e.roomId, e.callId, e.sender, outgoing: false), 'reject', busy: true));
      return;
    }
    final name = _mx.displayNameOf(e.roomId, e.sender);
    _incoming = IncomingCall(roomId: e.roomId, callId: e.callId, peer: e.sender, name: name);
    _timer?.cancel();
    _timer = Timer(left, _dropIncoming);
    unawaited(_native('ring', {'name': name}));
    notifyListeners();
  }

  Future<void> _switchTo(ImCallEvent e, _Call mine) async {
    _timer?.cancel();
    final next = _call = _Call(e.roomId, e.callId, e.sender, outgoing: false);
    await _voice.hangUp();
    if (!identical(_call, next)) return;
    unawaited(_send(next, 'accept'));
    await _voice.start(_mx.sessionForCall,
        roomId: e.roomId, withAgent: false, personName: _mx.displayNameOf(e.roomId, e.sender), callId: e.callId);
  }

  void _dropIncoming() {
    if (_incoming == null) return;
    _stopRinging();
    unawaited(_native('releaseScreen'));
    notifyListeners();
  }

  void _stopRinging() {
    _incoming = null;
    _timer?.cancel();
    unawaited(_native('stopRing'));
  }

  /// 语音部分的变化：对方进来了 / 通话结束了（自己挂断、通知栏挂断、出错都会到这里）
  void _onVoice() {
    final c = _call;
    if (c == null || _voice.callId != c.callId) return;
    if (_voice.inCall) {
      c.started = true;
      if (c.answeredAt == null && _voice.remoteJoined) {
        c.answeredAt = DateTime.now();
        _timer?.cancel();
      }
      return;
    }
    if (c.started) _finish(c);
  }

  void _finish(_Call c) {
    _call = null;
    _timer?.cancel();
    notifyListeners();
    if (c.outgoing && !c.invited) return; // 对方还不知道这通电话（正在发出的由 _dial 取消）
    if (!c.remoteEnded) unawaited(_send(c, c.outgoing && c.answeredAt == null ? 'cancel' : 'hangup'));
    if (!c.outgoing) return;
    final start = c.answeredAt;
    final text = start == null ? '📞 语音通话未接通（${c.result}）' : '📞 语音通话 ${_fmt(DateTime.now().difference(start))}';
    unawaited(_mx.sendNotice(c.roomId, text).catchError((Object e) => debugPrint('call record: $e')));
  }

  static String _fmt(Duration d) {
    String two(int n) => n.toString().padLeft(2, '0');
    return '${d.inHours > 0 ? '${d.inHours}:' : ''}${two(d.inMinutes.remainder(60))}:${two(d.inSeconds.remainder(60))}';
  }

  Future<void> _send(_Call c, String action, {bool busy = false}) async {
    try {
      await _mx.sendCallEvent(c.roomId, c.callId, action, busy: busy);
    } catch (e) {
      debugPrint('call $action: $e');
    }
  }

  Future<void> _native(String method, [Object? args]) async {
    if (defaultTargetPlatform != TargetPlatform.android) return;
    try {
      await _channel.invokeMethod<void>(method, args);
    } catch (e) {
      debugPrint('incoming call $method: $e');
    }
  }

  @override
  void dispose() {
    _sub.cancel();
    _timer?.cancel();
    _voice.removeListener(_onVoice);
    _channel.setMethodCallHandler(null);
    super.dispose();
  }
}
