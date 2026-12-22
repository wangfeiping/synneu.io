import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:http/http.dart' as http;
import 'package:livekit_client/livekit_client.dart';
import 'package:permission_handler/permission_handler.dart';
import 'package:record/record.dart';

import '../domain/im_models.dart';

enum CallState { idle, connecting, waitingAgent, active, ended, error }

/// 通话模式
enum CallMode {
  /// 语音识别 → 千问 → 语音合成（可打断，能调用工具，例如操作 Mac）
  standard('标准语音', '识别 → 大模型 → 合成，可打断，支持工具'),

  /// 端到端语音模型 MiniCPM-o：边听边说，自己决定何时开口（实验，同一时间只能一路）
  duplex('真全双工（实验）', '端到端语音模型，边听边说，自然插话；不能调用工具');

  final String label;
  final String description;
  const CallMode(this.label, this.description);
}

/// 语音 AI 的状态（LiveKit Agents 通过参与者属性 lk.agent.state 发布）
enum AgentState { unknown, initializing, listening, thinking, speaking }

/// 音频输出设备（Android 上 deviceId 固定为这几种）
enum AudioRoute {
  bluetooth('bluetooth', '蓝牙耳机'),
  /// 蓝牙耳机只连上了媒体通道（通话通道没连上）：声音走耳机，麦克风用手机的
  bluetoothMedia('bluetooth-a2dp', '蓝牙耳机（媒体通道，用手机麦克风）'),
  wired('wired-headset', '有线耳机'),
  speaker('speaker', '外放'),
  earpiece('earpiece', '听筒');

  final String deviceId;
  final String label;
  const AudioRoute(this.deviceId, this.label);

  bool get isHeadset => this == bluetooth || this == bluetoothMedia || this == wired;

  static AudioRoute? fromId(String id) => values.where((r) => r.deviceId == id).firstOrNull;
}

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
  CallMode _mode = CallMode.standard;
  AudioRoute _route = AudioRoute.speaker;
  List<AudioRoute> _routes = const [];
  final Map<AudioRoute, String> _routeNames = {};
  StreamSubscription<List<MediaDevice>>? _deviceSub;
  // Android：自己的音频路由通道（见 android/.../AudioRouteChannel.kt）；flutter_webrtc 自带的识别不到很多耳机
  static const _routeChannel = MethodChannel('io.synneu/audio_route');
  static bool get _nativeRoutes => defaultTargetPlatform == TargetPlatform.android;
  bool _userPicked = false;
  DateTime? _startedAt;
  final List<CallTranscript> _transcripts = [];

  CallState get state => _state;
  AgentState get agentState => _agentState;
  String? get error => _error;
  String? get matrixRoomId => _roomId;
  bool get muted => _muted;
  CallMode get mode => _mode;
  AudioRoute get route => _route;
  List<AudioRoute> get routes => _routes;
  String routeLabel(AudioRoute r) {
    final name = _routeNames[r];
    if (name == null || name.isEmpty) return r.label;
    if (r == AudioRoute.bluetooth) return '${r.label}（$name）';
    if (r == AudioRoute.bluetoothMedia) return '蓝牙耳机 $name（媒体通道，用手机麦克风）';
    return r.label;
  }
  DateTime? get startedAt => _startedAt;
  List<CallTranscript> get transcripts => List.unmodifiable(_transcripts);
  bool get inCall => _state == CallState.connecting || _state == CallState.waitingAgent || _state == CallState.active;

  String? agentIdentity;

  /// 发起通话。[roomId] 为 Matrix 房间 ID，通话文字记录会写回该房间。
  Future<void> start(ImSession session, {String? roomId, bool withAgent = true, CallMode mode = CallMode.standard}) async {
    if (inCall) return;
    _mode = mode;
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
      // Android 12+ 需要“附近的设备”权限才能识别蓝牙耳机；拒绝也不影响通话
      if (defaultTargetPlatform == TargetPlatform.android) {
        try {
          await Permission.bluetoothConnect.request();
        } catch (_) {}
      }

      // 锁屏 / 切后台时保持通话：带 microphone 类型的前台服务（必须在前台时启动，这里正是用户点了通话）
      if (_nativeRoutes) {
        try {
          await Permission.notification.request();
        } catch (_) {}
        try {
          await _routeChannel.invokeMethod('startCallService', {
            'title': '语音通话中 · ${mode.label}',
            'text': '锁屏后通话继续；点按返回',
          });
        } catch (e) {
          debugPrint('start call service: $e');
        }
        _routeChannel.setMethodCallHandler(_onNativeCall);
      }

      final res = await http
          .post(
            Uri.parse('${session.rtcAuthUrl}/v1/voice/token'),
            headers: {
              'Authorization': 'Bearer ${session.accessToken}',
              'Content-Type': 'application/json',
            },
            body: jsonEncode({'room_id': roomId, 'agent': withAgent, 'mode': mode.name}),
          )
          .timeout(const Duration(seconds: 15));
      if (res.statusCode != 200) {
        final body = utf8.decode(res.bodyBytes);
        String detail = body;
        try {
          detail = '${(jsonDecode(body) as Map<String, dynamic>)['detail'] ?? body}';
        } catch (_) {}
        throw Exception(res.statusCode == 409 || res.statusCode == 503 ? detail : '获取通话令牌失败（${res.statusCode}）：$detail');
      }
      final info = jsonDecode(utf8.decode(res.bodyBytes)) as Map<String, dynamic>;
      // 服务端可能改用其他模式（例如和 @mac 通话时真全双工不能调用工具，改为标准语音）
      if (info['mode'] == CallMode.standard.name && _mode != CallMode.standard) {
        _mode = CallMode.standard;
        notifyListeners();
      }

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
      _userPicked = false;
      await _refreshRoutes(autoSelect: true);
      if (!_nativeRoutes) {
        _deviceSub = Hardware.instance.onDeviceChange.stream.listen((_) => _refreshRoutes(autoSelect: true));
      }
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

  /// 读取当前可用的输出设备。autoSelect 时：耳机（蓝牙优先）一连上就切过去；
  /// 耳机断开或用户没手动选过时回到外放。
  Future<void> _refreshRoutes({bool autoSelect = false}) async {
    try {
      final found = <AudioRoute>[];
      _routeNames.clear();
      void add(String id, String name) {
        final r = AudioRoute.fromId(id);
        if (r != null && !found.contains(r)) {
          found.add(r);
          _routeNames[r] = name;
        }
      }

      if (_nativeRoutes) {
        final outs = await _routeChannel.invokeListMethod<Map<Object?, Object?>>('outputs') ?? const [];
        for (final d in outs) {
          add('${d['kind']}', '${d['name'] ?? ''}');
        }
      } else {
        for (final d in await Hardware.instance.audioOutputs()) {
          add(d.deviceId, d.label);
        }
      }
      found.sort((a, b) => a.index.compareTo(b.index));
      final added = found.where((r) => !_routes.contains(r)).toList();
      _routes = found;
      if (autoSelect) {
        final newHeadset = added.where((r) => r.isHeadset).firstOrNull;
        if (newHeadset != null) {
          await selectRoute(newHeadset, byUser: false); // 新插入/连上的耳机
        } else if (!found.contains(_route) || !_userPicked) {
          final headset = found.where((r) => r.isHeadset).firstOrNull;
          await selectRoute(headset ?? AudioRoute.speaker, byUser: false);
        } else if (_nativeRoutes) {
          // 设备变化时系统或 flutter_webrtc 可能把输出改掉了：恢复成用户选的
          final cur = await _routeChannel.invokeMethod<String>('current');
          if (cur != _route.deviceId) await selectRoute(_route, byUser: false);
        }
      }
    } catch (e) {
      debugPrint('audio outputs: $e');
    }
    notifyListeners();
  }

  Future<void> selectRoute(AudioRoute r, {bool byUser = true}) async {
    _route = r;
    if (byUser) _userPicked = true;
    try {
      if (_nativeRoutes) {
        final ok = await _routeChannel.invokeMethod<bool>('select', r.deviceId) ?? false;
        if (!ok) debugPrint('select audio output failed: ${r.deviceId}');
        notifyListeners();
        return;
      }
      if (r == AudioRoute.speaker || r == AudioRoute.earpiece) {
        // ignore: deprecated_member_use
        await Hardware.instance.setSpeakerphoneOn(r == AudioRoute.speaker);
      }
      // 选择具体设备（耳机必须走这一步；setSpeakerphoneOn(true) 会强制外放而盖过耳机）
      await Hardware.instance.selectAudioOutput(
        MediaDevice(r.deviceId, r.label, 'audiooutput', r.deviceId),
      );
    } catch (e) {
      debugPrint('select audio output: $e');
    }
    notifyListeners();
  }

  /// 刷新设备列表（打开选择菜单前调用）
  Future<void> refreshRoutes() => _refreshRoutes();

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

  /// 原生侧回调：设备变化 / 通知栏点了“挂断”
  Future<void> _onNativeCall(MethodCall c) async {
    if (c.method == 'changed' && inCall && _room != null) await _refreshRoutes(autoSelect: true);
    if (c.method == 'hangup' && inCall) await hangUp();
  }

  Future<void> _cleanup() async {
    await _deviceSub?.cancel();
    _deviceSub = null;
    if (_nativeRoutes) {
      _routeChannel.setMethodCallHandler(null);
      try {
        await _routeChannel.invokeMethod('reset');
        await _routeChannel.invokeMethod('stopCallService');
      } catch (_) {}
    }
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
