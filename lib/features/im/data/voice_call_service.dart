import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:livekit_client/livekit_client.dart';
import 'package:record/record.dart';

import '../domain/im_models.dart';

enum CallState { idle, connecting, waitingAgent, active, ended, error }

/// 语音 AI 的状态（LiveKit Agents 通过参与者属性 lk.agent.state 发布）
enum AgentState { unknown, initializing, listening, thinking, speaking }

/// 通话中的一段实时字幕
class CallTranscript {
  final String id;
  final bool fromAgent;
  String text;
  bool isFinal;
  CallTranscript(this.id, this.fromAgent, this.text, this.isFinal);
}

/// 全双工实时语音通话：
/// 1. 用 Matrix access token 向 rtc-auth 换取 LiveKit 令牌（身份 = Matrix 账号）；
/// 2. 连接 LiveKit 房间并打开麦克风（开启回声消除，外放时也可以随时打断 AI）；
/// 3. rtc-auth 在令牌里写入了派发规则，房间创建时语音 AI 自动加入。
class VoiceCallService extends ChangeNotifier {
  Room? _room;
  EventsListener<RoomEvent>? _listener;
  CallState _state = CallState.idle;
  AgentState _agentState = AgentState.unknown;
  String? _error;
  String? _roomId;
  bool _muted = false;
  bool _speaker = true;
  DateTime? _startedAt;
  final List<CallTranscript> _transcripts = [];

  CallState get state => _state;
  AgentState get agentState => _agentState;
  String? get error => _error;
  String? get matrixRoomId => _roomId;
  bool get muted => _muted;
  bool get speakerOn => _speaker;
  DateTime? get startedAt => _startedAt;
  List<CallTranscript> get transcripts => List.unmodifiable(_transcripts);
  bool get inCall => _state == CallState.connecting || _state == CallState.waitingAgent || _state == CallState.active;

  String? agentIdentity;

  /// 发起通话。[roomId] 为 Matrix 房间 ID，通话文字记录会写回该房间。
  Future<void> start(ImSession session, {String? roomId, bool withAgent = true}) async {
    if (inCall) return;
    _roomId = roomId;
    _error = null;
    _transcripts.clear();
    _agentState = AgentState.unknown;
    agentIdentity = null;
    _muted = false;
    _setState(CallState.connecting);

    try {
      if (!await AudioRecorder().hasPermission()) {
        throw Exception('没有麦克风权限');
      }

      final res = await http
          .post(
            Uri.parse('${session.rtcAuthUrl}/v1/voice/token'),
            headers: {
              'Authorization': 'Bearer ${session.accessToken}',
              'Content-Type': 'application/json',
            },
            body: jsonEncode({'room_id': roomId, 'agent': withAgent}),
          )
          .timeout(const Duration(seconds: 15));
      if (res.statusCode != 200) {
        throw Exception('获取通话令牌失败（${res.statusCode}）：${utf8.decode(res.bodyBytes)}');
      }
      final info = jsonDecode(utf8.decode(res.bodyBytes)) as Map<String, dynamic>;

      final room = Room(
        roomOptions: const RoomOptions(
          adaptiveStream: true,
          dynacast: true,
          defaultAudioCaptureOptions: AudioCaptureOptions(
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          ),
        ),
      );
      _room = room;
      _listener = room.createListener();
      _bindEvents(room);
      room.registerTextStreamHandler('lk.transcription', _onTranscription);

      await room.connect(info['url'] as String, info['token'] as String);
      await room.localParticipant?.setMicrophoneEnabled(true);
      await _applySpeaker();
      _startedAt = DateTime.now();

      for (final p in room.remoteParticipants.values) {
        _onRemote(p);
      }
      _setState(withAgent && agentIdentity == null ? CallState.waitingAgent : CallState.active);
    } catch (e) {
      _error = '$e';
      await _cleanup();
      _setState(CallState.error);
    }
  }

  void _bindEvents(Room room) {
    _listener!
      ..on<ParticipantConnectedEvent>((e) => _onRemote(e.participant))
      ..on<ParticipantAttributesChanged>((e) => _readAgentState(e.participant))
      ..on<ParticipantDisconnectedEvent>((e) {
        if (e.participant.identity == agentIdentity) {
          _agentState = AgentState.unknown;
          agentIdentity = null;
          notifyListeners();
        }
      })
      ..on<RoomDisconnectedEvent>((_) async {
        await _cleanup();
        if (_state != CallState.error) _setState(CallState.ended);
      });
  }

  void _onRemote(RemoteParticipant p) {
    if (p.kind == ParticipantKind.AGENT || p.attributes.containsKey('lk.agent.state')) {
      agentIdentity = p.identity;
      if (_state == CallState.waitingAgent) _state = CallState.active;
      _readAgentState(p);
    }
    notifyListeners();
  }

  void _readAgentState(Participant p) {
    final s = p.attributes['lk.agent.state'];
    if (s == null) return;
    agentIdentity ??= p.identity;
    _agentState = switch (s) {
      'initializing' => AgentState.initializing,
      'listening' => AgentState.listening,
      'thinking' => AgentState.thinking,
      'speaking' => AgentState.speaking,
      _ => AgentState.unknown,
    };
    if (_state == CallState.waitingAgent) _state = CallState.active;
    notifyListeners();
  }

  /// LiveKit Agents 把用户和 AI 的实时转写通过文本流（topic=lk.transcription）发送
  void _onTranscription(TextStreamReader reader, String identity) {
    final attrs = reader.info?.attributes ?? const {};
    final id = attrs['lk.segment_id'] ?? reader.info?.id ?? '${DateTime.now().microsecondsSinceEpoch}';
    final fromAgent = identity == agentIdentity || identity != _room?.localParticipant?.identity;
    var seg = _transcripts.where((t) => t.id == id).firstOrNull;
    if (seg == null) {
      seg = CallTranscript(id, fromAgent, '', false);
      _transcripts.add(seg);
      if (_transcripts.length > 50) _transcripts.removeAt(0);
    }
    final target = seg;
    final isFinal = attrs['lk.transcription_final'] == 'true';
    reader.listen(
      (chunk) {
        final piece = utf8.decode(chunk.content, allowMalformed: true);
        // 用户侧的转写每次发送完整文本；AI 侧逐字追加
        if (fromAgent) {
          target.text += piece;
        } else {
          target.text = piece;
        }
        notifyListeners();
      },
      onDone: () {
        target.isFinal = isFinal || target.isFinal;
        notifyListeners();
      },
      onError: (_) {},
    );
  }

  Future<void> toggleMute() async {
    _muted = !_muted;
    await _room?.localParticipant?.setMicrophoneEnabled(!_muted);
    notifyListeners();
  }

  Future<void> toggleSpeaker() async {
    _speaker = !_speaker;
    await _applySpeaker();
    notifyListeners();
  }

  Future<void> _applySpeaker() async {
    try {
      // 新版 SDK 建议用 AudioManager；这里保留旧接口以兼容较老的 livekit_client 版本
      // ignore: deprecated_member_use
      await Hardware.instance.setSpeakerphoneOn(_speaker);
    } catch (_) {}
  }

  Future<void> hangUp() async {
    await _cleanup();
    _setState(CallState.ended);
  }

  /// 回到空闲（离开通话页面时调用）
  void reset() {
    if (inCall) return;
    _state = CallState.idle;
    notifyListeners();
  }

  Future<void> _cleanup() async {
    final room = _room;
    _room = null;
    await _listener?.dispose();
    _listener = null;
    if (room != null) {
      try {
        room.unregisterTextStreamHandler('lk.transcription');
      } catch (_) {}
      await room.disconnect();
      await room.dispose();
    }
  }

  void _setState(CallState s) {
    _state = s;
    notifyListeners();
  }

  @override
  void dispose() {
    _cleanup();
    super.dispose();
  }
}
