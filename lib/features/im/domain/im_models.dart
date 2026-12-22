// synneu 私有通信网络（Matrix）领域模型。

/// 登录会话：保存到本地，App 重启后自动恢复。
class ImSession {
  /// Matrix homeserver，如 http://192.168.3.7:50000
  final String homeserver;

  /// rtc-auth 服务（Matrix 账号换 LiveKit 令牌），如 http://192.168.3.7:50001
  final String rtcAuthUrl;
  final String userId;
  final String accessToken;
  final String deviceId;

  const ImSession({
    required this.homeserver,
    required this.rtcAuthUrl,
    required this.userId,
    required this.accessToken,
    required this.deviceId,
  });

  /// server_name，如 synneu.io（从用户 ID 截取）
  String get serverName => userId.substring(userId.indexOf(':') + 1);

  Map<String, dynamic> toJson() => {
        'homeserver': homeserver,
        'rtcAuthUrl': rtcAuthUrl,
        'userId': userId,
        'accessToken': accessToken,
        'deviceId': deviceId,
      };

  factory ImSession.fromJson(Map<String, dynamic> j) => ImSession(
        homeserver: j['homeserver'] as String,
        rtcAuthUrl: j['rtcAuthUrl'] as String,
        userId: j['userId'] as String,
        accessToken: j['accessToken'] as String,
        deviceId: j['deviceId'] as String? ?? '',
      );
}

/// 一条消息（已经合并了编辑：显示的是最新内容）。
class ImMessage {
  final String eventId;
  final String sender;
  String body;
  final String msgtype;
  final DateTime time;

  /// 语音通话的文字记录（由语音 AI 写入）
  final bool isVoiceTranscript;

  /// 图片消息的 mxc:// 地址（如 mac_bot 发来的截图）
  final String? mediaUrl;

  /// 本地发送中、尚未得到服务器确认
  bool pending;

  ImMessage({
    required this.eventId,
    required this.sender,
    required this.body,
    required this.msgtype,
    required this.time,
    this.isVoiceTranscript = false,
    this.pending = false,
    this.mediaUrl,
  });

  bool get isImage => msgtype == 'm.image' && mediaUrl != null;

  /// AI 流式输出时，内容末尾带光标 ▍
  bool get isStreaming => body.endsWith('▍');
}

/// 房间（私聊或群组）。
class ImRoom {
  final String roomId;
  String? name;
  final Map<String, String> members = {}; // userId → 显示名（仅已加入的成员）
  final Map<String, String> invitedMembers = {}; // 已邀请、尚未加入
  final List<ImMessage> messages = [];
  bool invited;

  /// 向前翻页的分页令牌（/messages 的 from 参数）
  String? prevBatch;
  bool historyLoaded = false;

  ImRoom(this.roomId, {this.invited = false});

  DateTime get lastActive =>
      messages.isEmpty ? DateTime.fromMillisecondsSinceEpoch(0) : messages.last.time;

  ImMessage? get lastMessage => messages.isEmpty ? null : messages.last;

  /// 显示名称：房间名 > 其他成员的显示名 > 房间 ID
  String displayName(String myUserId) {
    if (name != null && name!.isNotEmpty) return name!;
    final others = members.entries.where((e) => e.key != myUserId).map((e) => e.value).toList();
    if (others.isNotEmpty) return others.join('、');
    final invited = invitedMembers.entries.where((e) => e.key != myUserId).map((e) => e.value).toList();
    if (invited.isNotEmpty) return invited.join('、');
    return roomId;
  }

  bool get isGroup => members.length > 2;
}
