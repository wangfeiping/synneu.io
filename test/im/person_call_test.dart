// 真人通话的呼叫流程：两端用假的消息通道和假的语音连接，不需要部署 servers/。
import 'dart:async';

import 'package:fake_async/fake_async.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synneu_io/features/im/data/matrix_service.dart';
import 'package:synneu_io/features/im/data/person_call_service.dart';
import 'package:synneu_io/features/im/data/voice_call_service.dart';
import 'package:synneu_io/features/im/domain/im_models.dart';

/// 一个 Matrix 房间：事件按发送顺序送到两端
class Hub {
  final clients = <FakeMatrix>[];
  final events = <String>[];
  final notices = <String>[];
  Duration delay = const Duration(milliseconds: 50);
  Duration age = Duration.zero;
}

class FakeMatrix extends MatrixService {
  final Hub hub;
  final String me, other;
  final _in = StreamController<ImCallEvent>.broadcast(sync: true);
  final _room = ImRoom('!r');
  FakeMatrix(this.hub, this.me, this.other) {
    hub.clients.add(this);
  }
  @override
  String get myUserId => me;
  @override
  Stream<ImCallEvent> get callEvents => _in.stream;
  @override
  ImRoom? room(String roomId) => _room;
  @override
  String? peerOf(ImRoom r) => other;
  @override
  String displayNameOf(String roomId, String userId) => userId;
  @override
  Future<String> openDirectChat(String userId) async => '!r';
  @override
  Future<void> sendNotice(String roomId, String text) async => hub.notices.add(text);
  @override
  Future<void> sendCallEvent(String roomId, String callId, String action, {bool busy = false}) async {
    hub.events.add('$me $action${busy ? ' busy' : ''}');
    Timer(hub.delay, () {
      for (final c in hub.clients) {
        c._in.add(ImCallEvent(roomId: roomId, sender: me, callId: callId, action: action, busy: busy, age: hub.age));
      }
    });
  }
}

class FakeVoice extends VoiceCallService {
  static final rooms = <String, List<FakeVoice>>{};
  CallState _s = CallState.idle;
  String? _id, note;
  bool _joined = false, fail = false;
  @override
  CallState get state => _s;
  @override
  bool get inCall => _s == CallState.connecting || _s == CallState.waitingAgent || _s == CallState.active;
  @override
  String? get callId => _id;
  @override
  bool get remoteJoined => _joined;
  void _set(CallState s) {
    _s = s;
    notifyListeners();
  }

  @override
  Future<void> start(Future<ImSession?> Function() endpoint,
      {String? roomId, bool withAgent = true, CallMode mode = CallMode.standard, String? personName, String? callId}) async {
    expect(withAgent, isFalse);
    _id = callId;
    _joined = false;
    note = null;
    _set(CallState.connecting);
    await Future<void>.delayed(const Duration(milliseconds: 100));
    if (_s != CallState.connecting || _id != callId) return;
    if (fail) return _set(CallState.error);
    final room = rooms.putIfAbsent(callId!, () => [])..add(this);
    _set(CallState.waitingAgent);
    if (room.length == 2) {
      for (final v in room) {
        v._joined = true;
        v._set(CallState.active);
      }
    }
  }

  @override
  Future<void> hangUp({String? note}) async {
    if (!inCall) return;
    this.note = note;
    rooms[_id]?.remove(this);
    _set(CallState.ended);
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late Hub hub;
  late FakeVoice va, vb;
  late PersonCallService a, b;

  void run(void Function(FakeAsync t) body) => fakeAsync((t) {
        FakeVoice.rooms.clear();
        hub = Hub();
        va = FakeVoice();
        vb = FakeVoice();
        a = PersonCallService(FakeMatrix(hub, '@a:x', '@b:x'), va);
        b = PersonCallService(FakeMatrix(hub, '@b:x', '@a:x'), vb);
        body(t);
        t.elapse(const Duration(minutes: 1));
        expect(a.inCall || b.inCall, isFalse);
        expect(a.incoming ?? b.incoming, isNull);
      });
  const s1 = Duration(seconds: 1);

  test('呼叫 → 响铃 → 接听 → 挂断，留下时长', () => run((t) {
        a.call('@b:x', 'b');
        t.elapse(s1);
        expect(b.incoming?.name, '@a:x');
        expect(vb.inCall, isFalse);
        b.accept();
        t.elapse(const Duration(minutes: 2)); // 接通后不会因为响铃超时而断开
        expect((va.state, vb.state), (CallState.active, CallState.active));
        vb.hangUp();
        t.elapse(s1);
        expect(va.state, CallState.ended);
        expect(va.note, '对方已挂断');
        expect(hub.events, ['@a:x invite', '@b:x accept', '@b:x hangup']);
        expect(hub.notices.single, startsWith('📞 语音通话 0'));
      }));

  test('拒接', () => run((t) {
        a.call('@b:x', 'b');
        t.elapse(s1);
        b.reject();
        t.elapse(s1);
        expect(va.note, '对方拒绝了通话');
        expect(hub.notices.single, contains('已拒绝'));
        expect(hub.events, ['@a:x invite', '@b:x reject']);
      }));

  test('呼叫方取消、无人接听：对方停止响铃', () => run((t) {
        a.call('@b:x', 'b');
        t.elapse(s1);
        va.hangUp();
        t.elapse(s1);
        expect(b.incoming, isNull);
        a.call('@b:x', 'b');
        t.elapse(const Duration(seconds: 50));
        expect(b.incoming, isNull);
        expect(va.note, '对方没有接听');
        expect(hub.notices, [contains('已取消'), contains('无人接听')]);
      }));

  test('还没通知对方就挂断或连接失败：对方不会响铃', () => run((t) {
        a.call('@b:x', 'b');
        t.elapse(const Duration(milliseconds: 50));
        va.hangUp();
        t.elapse(s1);
        va.fail = true;
        a.call('@b:x', 'b');
        t.elapse(s1);
        expect(hub.events, isEmpty);
        expect(a.inCall, isFalse);
      }));

  test('正在通话：自动回复忙；过期的来电不响铃', () => run((t) {
        vb._set(CallState.active);
        a.call('@b:x', 'b');
        t.elapse(s1);
        expect(b.incoming, isNull);
        expect(va.note, '对方正在通话中');
        expect(hub.notices.single, contains('对方忙'));
        vb._set(CallState.ended);
        hub.age = const Duration(minutes: 5);
        a.call('@b:x', 'b');
        t.elapse(s1);
        expect(b.incoming, isNull);
        va.hangUp();
      }));

  test('两个人同时呼叫对方：接到同一通电话里', () => run((t) {
        a.call('@b:x', 'b');
        b.call('@a:x', 'a');
        t.elapse(const Duration(seconds: 3));
        expect((va.state, vb.state), (CallState.active, CallState.active));
        expect(va.callId, vb.callId);
        va.hangUp();
        t.elapse(s1);
        expect(vb.state, CallState.ended);
        expect(hub.notices, hasLength(1));
      }));
}
