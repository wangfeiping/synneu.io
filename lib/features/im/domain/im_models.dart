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

/// 联系人（服务器上的一个账号）
class ImContact {
  final String userId;
  final String name;
  final bool isAi;
  final String about;

  /// 能不能打电话：真人都可以，AI 要有语音端
  final bool canCall;

  const ImContact({required this.userId, required this.name, this.isAi = false, this.about = '', this.canCall = true});

  String get localpart => userId.split(':').first.replaceFirst('@', '');

  factory ImContact.fromJson(Map<String, dynamic> j) => ImContact(
        userId: j['user_id'] as String,
        name: j['name'] as String,
        isAi: j['ai'] == true,
        about: j['about'] as String? ?? '',
        canCall: j['call'] == true,
      );
}

/// 真人通话的联络事件（io.synneu.call），含义见 PersonCallService
class ImCallEvent {
  final String roomId;
  final String sender;
  final String callId;
  final String action;
  final bool busy;
  final Duration age; // 服务器收到它之后过了多久
  const ImCallEvent({
    required this.roomId,
    required this.sender,
    required this.callId,
    required this.action,
    this.busy = false,
    this.age = Duration.zero,
  });
}

/// 服务器的局域网备用地址：默认地址（公网 IPv6）连不上时使用。
class LanFallback {
  /// 只有登录的是这个地址时才启用
  final String primaryHomeserver;
  final String homeserver;
  final String rtcAuthUrl;

  /// 核对服务器身份的密钥：别处的局域网里同一个 IP 可能是别人的设备，核对通过才发送登录凭据
  final String identityKey;

  const LanFallback({
    required this.primaryHomeserver,
    required this.homeserver,
    required this.rtcAuthUrl,
    required this.identityKey,
  });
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

  /// 图片消息的 mxc:// 地址（如 @mac 发来的截图）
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

  /// 已退出的成员：对方删除会话后，仍能认出这是和谁的会话
  final Map<String, String> leftMembers = {};

  /// 房间创建时间（毫秒）；本地刚建、尚未同步到时为 null
  int? createdAt;

  /// 对方邀请我时标明是私聊（m.room.member 的 is_direct），以及邀请人
  bool invitedAsDirect = false;
  String? inviter;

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

  /// 两个人的会话：返回对方的用户 ID；群组返回 null。
  ///
  /// 按成员判断，不依赖 m.direct（其他客户端或对方建的房间不会记在里面）。
  /// [voiceUserId]：打电话时自动加入的语音助手，不算第三个人。
  String? directPeer(String myUserId, String voiceUserId) {
    final active = {...members.keys, ...invitedMembers.keys}..remove(myUserId);
    if (name != null && name!.isNotEmpty) {
      // 起过名字的群组：只剩两个人时仍然是群组；从来只有两个人的才算
      final ever = {...active, ...leftMembers.keys}..remove(myUserId);
      return ever.length == 1 ? ever.first : null;
    }
    final others = active.isNotEmpty ? active : ({...leftMembers.keys}..remove(myUserId));
    if (others.length > 1) others.remove(voiceUserId);
    return others.length == 1 ? others.first : null;
  }
}
