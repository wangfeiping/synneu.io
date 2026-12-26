import 'package:flutter_test/flutter_test.dart';
import 'package:livekit_client/livekit_client.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:synneu_io/features/im/data/call_audio_capture.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('默认关闭，打开后能保存', () async {
    SharedPreferences.setMockInitialValues({});
    await CallAudioCapture.load(available: true);
    expect(CallAudioCapture.available, isTrue);
    expect(CallAudioCapture.enabled, isFalse);
    await CallAudioCapture.setEnabled(true);
    await CallAudioCapture.load(available: true);
    expect(CallAudioCapture.enabled, isTrue);
  });

  test('没有配置：不显示；以前打开过也按关闭处理', () async {
    SharedPreferences.setMockInitialValues({'im.call_audio_capturable': true});
    await CallAudioCapture.load();
    expect(CallAudioCapture.available, isFalse);
    expect(CallAudioCapture.enabled, isFalse);
  });

  test('关闭时用 WebRTC 默认值；打开时按媒体播放，不进入通话模式', () {
    expect(CallAudioCapture.optionsFor(false), isNull);
    final a = CallAudioCapture.optionsFor(true)!.android;
    expect(a.usageType, AndroidAudioAttributesUsageType.media);
    expect(a.audioMode, AndroidAudioMode.normal);
  });
}
