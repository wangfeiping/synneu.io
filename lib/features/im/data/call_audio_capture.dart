import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:livekit_client/livekit_client.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// “允许录屏录到通话声音”开关，默认关闭。
/// 打包时 servers/.env 的 TEST_FEATURES=true 才有这个开关（见 build-apk.sh）；否则不显示，功能也一律关闭。
///
/// Android 录“系统声音”时只收媒体 / 游戏 / 未指定用途的声音，标记为语音通话的一律排除，
/// 而 WebRTC 默认正是语音通话。打开后把播放用途改成媒体，也不进入系统的通话模式
/// （原生 Android 只改用途就能录到；用户的手机上那样录不到，再退出通话模式后真机已确认可以）。
/// 代价：声音输出由系统决定（听筒、蓝牙通话通道不起作用），硬件回声消除可能变差。
///
/// WebRTC 只在第一次初始化时读取用途，所以打过电话之后再切换，要重启 App 才生效。
class CallAudioCapture {
  CallAudioCapture._();

  static const _channel = MethodChannel('io.synneu/audio_route');
  static const _prefsKey = 'im.call_audio_capturable';
  static const _configured = bool.fromEnvironment('TEST_FEATURES');
  static bool _available = _configured;
  static bool _enabled = false;
  static bool? _applied; // WebRTC 初始化时用的值；null 表示还没初始化

  /// 是否显示开关
  static bool get available => _available;

  static bool get enabled => _available && _enabled;

  /// 当前设置和 WebRTC 正在用的不一致
  /// 本次启动后的通话实际上能不能被录屏录到（通话页据此显示提示）
  static bool get active => _applied ?? false;

  static bool get needsRestart => _applied != null && _applied != enabled;

  static Future<void> load({@visibleForTesting bool available = _configured}) async {
    _available = available;
    _enabled = (await SharedPreferences.getInstance()).getBool(_prefsKey) ?? false;
  }

  static Future<void> setEnabled(bool value) async {
    _enabled = value;
    await (await SharedPreferences.getInstance()).setBool(_prefsKey, value);
  }

  static AudioSessionOptions? optionsFor(bool capturable) => capturable
      ? const AudioSessionOptions.communication(
          android: AndroidAudioSessionConfiguration(
            audioMode: AndroidAudioMode.normal,
            manageAudioFocus: true,
            focusMode: AndroidAudioFocusMode.gain,
            streamType: AndroidAudioStreamType.music,
            usageType: AndroidAudioAttributesUsageType.media,
            contentType: AndroidAudioAttributesContentType.speech,
          ),
        )
      : null;

  /// 创建 Room 之前调用；只有第一次有效
  static Future<void> apply() async {
    if (_applied != null || defaultTargetPlatform != TargetPlatform.android) return;
    final value = enabled;
    await _channel.invokeMethod<void>('mediaMode', value);
    await LiveKitClient.initialize(initialAudioSessionOptions: optionsFor(value));
    _applied = value;
  }
}
