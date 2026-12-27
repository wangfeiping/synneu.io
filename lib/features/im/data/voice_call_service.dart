import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:http/http.dart' as http;
import 'package:livekit_client/livekit_client.dart';
import 'package:permission_handler/permission_handler.dart';
import 'package:record/record.dart';

import '../domain/im_models.dart';
import 'call_audio_capture.dart';
import 'matrix_service.dart';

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
  String? _callId;
  Future<ImSession?> Function()? _endpoint;
  Uri? _livekitUrl;
  bool _withAgent = true;
  String? _personName; // 打给真人时对方的名字；和 AI 通话时为 null
  bool _remoteJoined = false;
  Timer? _peerGone;
  String? _endNote;
  bool _reconnecting = false;
  bool _rejoining = false;
  Timer? _takeOver;
  int _callGen = 0; // 每次拨打、挂断加一：让上一通电话里还没完成的重连作废
  bool _muted = false;
  VideoTrack? _screen;
  bool _screenBusy = false;
  bool _soundBusy = false;
  bool _soundWanted = false; // 断线重新加入后，自动恢复电脑声音
  bool _screenWanted = false; // 断线重新加入后，自动恢复之前打开的画面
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

  /// 对方的名字；和 AI 通话时为 null
  String? get personName => _personName;

  /// 接电话的 AI 的名字；还没进来时为 null
  String? get agentName {
    final name = _personName == null ? _agent?.name : null;
    return name == null || name.isEmpty ? null : name;
  }

  /// 对方（AI 或真人）进来过
  bool get remoteJoined => _remoteJoined;

  /// 通话结束的原因，例如“对方没有接听”
  String? get endNote => _endNote;

  /// 这通电话的唯一 ID：断线重连时不变，凭它回到同一个 AI；重新拨打会换新的
  String? get callId => _callId;
  bool get muted => _muted;

  /// 对方电脑的实时画面；没有打开时为 null
  VideoTrack? get screen => _screen;

  /// 这个 AI 支持“看屏幕”（能操作电脑的 bot 会在参与者属性里说明）
  bool get screenAvailable => inCall && _agent?.attributes[_screenKey] != null;

  /// 正在听对方电脑的声音
  bool get soundOn => _agent?.attributes[_soundKey] == 'on';

  /// 可以打开电脑声音：对方支持，并且正在看画面
  bool get soundAvailable => inCall && _screen != null && _agent?.attributes[_soundKey] != null;

  /// 正在等对方打开或关闭电脑声音
  bool get soundBusy => _soundBusy;

  /// 正在等对方打开或关闭画面
  bool get screenBusy => _screenBusy;

  /// 通话中网络断了，正在自动重连
  bool get reconnecting => _reconnecting;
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

  /// 发起通话。[endpoint] 返回当前可用的服务器地址和登录凭据，重连时会再次调用；
  /// [roomId] 为 Matrix 房间 ID，通话文字记录会写回该房间。
  /// 打给真人时传 [personName] 和双方共用的 [callId]，见 PersonCallService。
  Future<void> start(Future<ImSession?> Function() endpoint,
      {String? roomId, bool withAgent = true, CallMode mode = CallMode.standard, String? personName, String? callId}) async {
    if (inCall) return;
    final gen = ++_callGen;
    _endpoint = endpoint;
    _withAgent = withAgent;
    _mode = mode;
    _roomId = roomId;
    _callId = callId ?? newCallId();
    _personName = personName;
    _remoteJoined = false;
    _endNote = null;
    _startedAt = null;
    _error = null;
    _transcripts.clear();
    _agentState = AgentState.unknown;
    agentIdentity = null;
    _muted = false;
    _screenWanted = false;
    _soundWanted = false;
    _reconnecting = false;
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
            'title': personName == null ? '语音通话中 · ${mode.label}' : '和$personName语音通话中',
            'text': '锁屏后通话继续；点按返回',
          });
        } catch (e) {
          debugPrint('start call service: $e');
        }
        _routeChannel.setMethodCallHandler(_onNativeCall);
      }

      _userPicked = false;
      await _join(gen);
      if (gen != _callGen) return; // 连接途中挂断了
      if (!_nativeRoutes) {
        _deviceSub = Hardware.instance.onDeviceChange.stream.listen((_) => _refreshRoutes(autoSelect: true));
      }
      if (personName == null) _startedAt = DateTime.now(); // 真人从对方接听时开始计时
      _setState(_waitingRemote ? CallState.waitingAgent : CallState.active);
    } catch (e) {
      if (gen != _callGen) return;
      _error = MatrixService.describeError(e);
      await _cleanup();
      _setState(CallState.error);
    }
  }

  /// 换取令牌并加入 LiveKit 房间（首次拨打和断线后重新加入都用它）
  Future<void> _join(int gen) async {
    final ep = await _endpoint?.call();
    if (ep == null) throw Exception('还没有登录');
    final info = await _fetchToken(ep);
    // 服务端可能改用其他模式（例如和 @mac 通话时真全双工不能调用工具，改为标准语音）
    if (info['mode'] == CallMode.standard.name && _mode != CallMode.standard) {
      _mode = CallMode.standard;
      notifyListeners();
    }
    final url = info['url'] as String;
    // 服务端默认按 App 访问它的主机名返回地址；配置成固定地址时不换
    _livekitUrl = Uri.parse(url).host == Uri.parse(ep.rtcAuthUrl).host ? Uri.parse(url) : null;
    if (gen != _callGen) return;

    await CallAudioCapture.apply();
    if (gen != _callGen) return;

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

    await room.connect(url, info['token'] as String).timeout(const Duration(seconds: 15));
    if (gen != _callGen) return;
    await room.localParticipant?.setMicrophoneEnabled(!_muted);
    await _refreshRoutes(autoSelect: true);
    for (final p in room.remoteParticipants.values) {
      _onRemote(p);
    }
    unawaited(_restoreScreen());
  }

  // ── 看屏幕 ─────────────────────────────────────────────────────
  // 服务端见 servers/bot/voice/screen_share.py：属性 off / on 表示是否支持、是否打开；用同名 RPC 开关。

  static const _screenKey = 'io.synneu.screen';
  static const _soundKey = 'io.synneu.screen_audio'; // 电脑声音，用法相同；要先打开画面

  RemoteParticipant? get _agent => _room?.remoteParticipants[agentIdentity];

  /// 打开或关闭对方电脑的画面；失败时返回原因
  Future<String?> setScreen(bool on) async {
    if (_room == null || agentIdentity == null || _screenBusy) return null;
    _screenBusy = true;
    _screenWanted = on;
    if (!on) _soundWanted = false; // 对方关画面时会一起关掉声音
    notifyListeners();
    final err = await _switch(_screenKey, on);
    if (err != null) _screenWanted = false;
    _screenBusy = false;
    notifyListeners();
    return err;
  }

  /// 打开或关闭对方电脑的声音；失败时返回原因
  Future<String?> setSound(bool on) async {
    if (_room == null || agentIdentity == null || _soundBusy) return null;
    _soundBusy = true;
    _soundWanted = on;
    notifyListeners();
    final err = await _switch(_soundKey, on);
    if (err != null) _soundWanted = false;
    _soundBusy = false;
    notifyListeners();
    return err;
  }

  Future<String?> _switch(String key, bool on) async {
    try {
      await _room!.localParticipant!.performRpc(PerformRpcParams(
        destinationIdentity: agentIdentity!,
        method: key,
        payload: jsonEncode({'on': on}),
        responseTimeoutMs: const Duration(seconds: 25),
      ));
      return null;
    } catch (e) {
      debugPrint('$key: $e');
      return e is RpcError && e.code == 1500 ? e.message : '没有成功，请再试一次';
    }
  }

  Future<void> _restoreScreen() async {
    final sound = _soundWanted;
    if (_screenWanted && _agent?.attributes[_screenKey] == 'off') await setScreen(true);
    if (sound && _screenWanted && _agent?.attributes[_soundKey] == 'off') await setSound(true);
  }

  void _onTrack(RemoteTrackPublication pub, Track? track) {
    if (pub.source != TrackSource.screenShareVideo) return;
    _screen = track is VideoTrack ? track : null;
    if (_screen != null) _screenWanted = true; // 也可能是说“给我看屏幕”打开的
    notifyListeners();
  }

  bool get _waitingRemote => (_withAgent || _personName != null) && agentIdentity == null;

  static String newCallId() {
    final r = Random.secure();
    return List.generate(16, (_) => r.nextInt(256).toRadixString(16).padLeft(2, '0')).join();
  }

  Future<Map<String, dynamic>> _fetchToken(ImSession ep) async {
    final res = await http
        .post(
          Uri.parse('${ep.rtcAuthUrl}/v1/voice/token'),
          headers: {
            'Authorization': 'Bearer ${ep.accessToken}',
            'Content-Type': 'application/json',
          },
          body: jsonEncode({'room_id': _roomId, 'call_id': _callId, 'agent': _withAgent, 'mode': _mode.name, if (_personName != null) 'person': true}),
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
    return jsonDecode(utf8.decode(res.bodyBytes)) as Map<String, dynamic>;
  }

  // ── 断线重连 ───────────────────────────────────────────────────
  // LiveKit 会自己重连，但一直用拨号时的地址，这里在每次尝试前换成当前能用的地址（局域网 IPv4 / 公网 IPv6）。
  // 断得久了它的重连流程会卡住（实测断网 80 秒后不再恢复，也不报失败），所以超过 [_takeOverAfter] 就由这里接管：
  // 丢掉旧连接，带着同一个通话 ID 重新换令牌，回到同一个房间，AI 会在房间里等着（比 [_rejoinLimit] 稍久）。

  /// 重新选择重连用的地址（重连开始、每次尝试前、网络变化时）
  Future<void> updateServer() async {
    final base = _livekitUrl;
    final room = _room;
    if (base == null || room == null) return;
    final ep = await _endpoint?.call();
    if (ep == null || !identical(room, _room)) return;
    // 库没有公开换地址的接口；升级 livekit_client 时要确认它仍在每次重连时读取 engine.url
    // ignore: invalid_use_of_internal_member
    room.engine.url = base.replace(host: Uri.parse(ep.rtcAuthUrl).host).toString();
  }

  void _onReconnecting() {
    if (_rejoining) return;
    _reconnecting = true;
    final gen = _callGen;
    _takeOver ??= Timer(_takeOverAfter, () => _rejoin(gen));
    notifyListeners();
    updateServer();
  }

  Future<void> _onReconnected(Room room) async {
    if (!identical(room, _room) || _rejoining) return;
    _takeOver?.cancel();
    _takeOver = null;
    _reconnecting = false;
    for (final p in room.remoteParticipants.values) {
      _onRemote(p);
    }
    notifyListeners();
    await _refreshRoutes(autoSelect: true);
    unawaited(_restoreScreen());
    // 真全双工的 AI 由 rtc-auth 通知加入：断得太久它已经离开时，重新请它进来（还在时服务端不会重复加入）
    if (_mode != CallMode.duplex || !_withAgent) return;
    await Future<void>.delayed(const Duration(seconds: 3));
    if (!identical(room, _room) || agentIdentity != null) return;
    try {
      final ep = await _endpoint?.call();
      if (ep != null) await _fetchToken(ep);
    } catch (e) {
      debugPrint('recall duplex agent: $e');
    }
  }

  static const _takeOverAfter = Duration(seconds: 20);
  static const _rejoinLimit = Duration(minutes: 3);

  /// 接管重连：保持通话界面和前台服务，继续尝试重新加入
  Future<void> _rejoin(int gen) async {
    if (gen != _callGen || _rejoining) return;
    _rejoining = true;
    _takeOver?.cancel();
    _takeOver = null;
    try {
      await _rejoinLoop(gen);
    } finally {
      if (gen == _callGen) _rejoining = false; // 挂断、重新拨打时已经重置
    }
  }

  Future<void> _rejoinLoop(int gen) async {
    final end = DateTime.now().add(_rejoinLimit);
    _reconnecting = true;
    _agentState = AgentState.unknown;
    agentIdentity = null;
    notifyListeners();
    while (gen == _callGen) {
      await _closeRoom(leave: false);
      if (gen != _callGen) return;
      try {
        await _join(gen);
        if (gen != _callGen) return;
        _reconnecting = false;
        _setState(_waitingRemote ? CallState.waitingAgent : CallState.active);
        return;
      } catch (e) {
        debugPrint('rejoin: $e');
        if (gen != _callGen) return;
        if (DateTime.now().isAfter(end)) {
          _error = '网络中断太久，通话已结束：${MatrixService.describeError(e)}';
          _callGen++;
          await _cleanup();
          _setState(CallState.error);
          return;
        }
      }
      await Future<void>.delayed(const Duration(seconds: 2));
    }
  }

  void _bindEvents(Room room) {
    _listener!
      ..on<ParticipantConnectedEvent>((e) => _onRemote(e.participant))
      ..on<ParticipantAttributesChanged>((e) {
        if (!_reconnecting && !_screenBusy && e.attributes[_screenKey] == 'off') _screenWanted = false; // 对方关掉了
        if (!_reconnecting && !_soundBusy && e.attributes[_soundKey] == 'off') _soundWanted = false;
        _readAgentState(e.participant);
        notifyListeners();
      })
      ..on<TrackSubscribedEvent>((e) => _onTrack(e.publication, e.track))
      ..on<TrackUnsubscribedEvent>((e) => _onTrack(e.publication, null))
      ..on<ParticipantDisconnectedEvent>((e) {
        if (e.participant.identity == agentIdentity) {
          _agentState = AgentState.unknown;
          agentIdentity = null;
          if (_personName != null && inCall) {
            // 正常挂断会收到通知；没收到就是对方断网了，等到对方放弃重连为止
            _state = CallState.waitingAgent;
            _peerGone?.cancel();
            _peerGone = Timer(_rejoinLimit + const Duration(seconds: 20), () => hangUp(note: '对方网络中断，通话已结束'));
          }
          notifyListeners();
        }
      })
      ..on<RoomResumingEvent>((_) => _onReconnecting())
      ..on<RoomReconnectingEvent>((_) => _onReconnecting())
      ..on<RoomAttemptReconnectEvent>((_) => _onReconnecting())
      ..on<RoomReconnectedEvent>((_) => _onReconnected(room))
      ..on<RoomDisconnectedEvent>((e) async {
        if (!identical(room, _room)) return; // 已经挂断或正在重新加入
        // 首次连接失败由 start() 处理；重新加入失败由 _rejoin() 处理
        if (_state == CallState.connecting || _rejoining) return;
        const ended = {
          DisconnectReason.clientInitiated,
          DisconnectReason.participantRemoved,
          DisconnectReason.roomDeleted,
          DisconnectReason.duplicateIdentity,
        };
        if (!ended.contains(e.reason)) {
          await _rejoin(_callGen);
          return;
        }
        _callGen++;
        await _cleanup();
        if (_state != CallState.error) _setState(CallState.ended);
      });
  }

  void _onRemote(RemoteParticipant p) {
    if (_personName != null || p.kind == ParticipantKind.AGENT || p.attributes.containsKey('lk.agent.state')) {
      agentIdentity = p.identity;
      _remoteJoined = true;
      _peerGone?.cancel();
      if (_personName != null) _startedAt ??= DateTime.now();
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

  Future<void> hangUp({String? note}) async {
    if (!inCall) return;
    _callGen++;
    _endNote = note;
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
    _reconnecting = false;
    _rejoining = false;
    _takeOver?.cancel();
    _takeOver = null;
    _peerGone?.cancel();
    _peerGone = null;
    await _deviceSub?.cancel();
    _deviceSub = null;
    if (_nativeRoutes) {
      _routeChannel.setMethodCallHandler(null);
      try {
        await _routeChannel.invokeMethod('reset');
        await _routeChannel.invokeMethod('stopCallService');
      } catch (_) {}
    }
    await _closeRoom();
  }

  /// [leave] 告诉服务器“我挂断了”，AI 会立即离开；重连前丢弃旧连接时不能发
  Future<void> _closeRoom({bool leave = true}) async {
    final room = _room;
    _room = null;
    _screen = null;
    await _listener?.dispose();
    _listener = null;
    if (room != null) {
      try {
        room.unregisterTextStreamHandler('lk.transcription');
      } catch (_) {}
      // 断网时等不到服务器确认，不能一直等
      if (leave) {
        try {
          await room.disconnect().timeout(const Duration(seconds: 3));
        } catch (_) {}
      }
      unawaited(room.dispose().then((_) {}, onError: (Object e) => debugPrint('dispose room: $e')));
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
