import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:livekit_client/livekit_client.dart';

import '../data/voice_call_service.dart';

int _watching = 0; // 小窗口和全屏切换时新旧两个会短暂并存

/// 看画面时不让手机自动熄屏
Future<void> _keepScreenOn(bool on) async {
  _watching += on ? 1 : -1;
  if (_watching != (on ? 1 : 0)) return;
  if (defaultTargetPlatform != TargetPlatform.android) return;
  try {
    await const MethodChannel('io.synneu/audio_route').invokeMethod('keepScreenOn', on);
  } catch (e) {
    debugPrint('keep screen on: $e');
  }
}

/// 可以双指放大、拖动的电脑画面
class _ZoomableScreen extends StatefulWidget {
  final VideoTrack track;
  const _ZoomableScreen({super.key, required this.track});
  @override
  State<_ZoomableScreen> createState() => _ZoomableScreenState();
}

class _ZoomableScreenState extends State<_ZoomableScreen> {
  @override
  void initState() {
    super.initState();
    _keepScreenOn(true);
  }

  @override
  void dispose() {
    _keepScreenOn(false);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => InteractiveViewer(
        maxScale: 6,
        child: VideoTrackRenderer(
          widget.track,
          fit: VideoViewFit.contain,
          // 画面里是文字，按最高清晰度接收；否则小窗口会收到缩小后的画面，放大就模糊
          adaptiveStreamPixelDensity: const AdaptiveStreamPixelDensity.fixed(3),
          placeholderBuilder: (_) => const Center(child: CircularProgressIndicator()),
        ),
      );
}

/// “电脑声音”开关；对方不支持时不显示
class _SoundButton extends StatelessWidget {
  final VoiceCallService call;
  const _SoundButton(this.call);

  @override
  Widget build(BuildContext context) => call.soundAvailable
      ? IconButton.filledTonal(
          icon: Icon(call.soundBusy
              ? Icons.hourglass_top
              : call.soundOn
                  ? Icons.volume_up
                  : Icons.volume_off),
          tooltip: call.soundOn ? '关闭电脑声音' : '打开电脑声音',
          onPressed: call.soundBusy
              ? null
              : () async {
                  final messenger = ScaffoldMessenger.of(context);
                  final on = !call.soundOn;
                  final err = await call.setSound(on);
                  final text = err ?? (on ? '已打开电脑声音。外放时建议把麦克风静音，免得 AI 把视频里的话当成你说的' : '已关闭电脑声音');
                  messenger.showSnackBar(SnackBar(content: Text(text), duration: const Duration(seconds: 4)));
                },
        )
      : const SizedBox.shrink();
}

/// 通话页上方的画面窗口
class ScreenPanel extends StatelessWidget {
  final VideoTrack track;
  final VoiceCallService call;
  final VoidCallback onFullScreen;
  const ScreenPanel({super.key, required this.track, required this.call, required this.onFullScreen});

  @override
  Widget build(BuildContext context) => AspectRatio(
        aspectRatio: 16 / 9,
        child: ColoredBox(
          color: Colors.black,
          child: Stack(children: [
            Positioned.fill(child: _ZoomableScreen(key: const ValueKey('panel'), track: track)),
            Positioned(
              right: 4,
              bottom: 4,
              child: Row(children: [
                _SoundButton(call),
                IconButton.filledTonal(
                  icon: const Icon(Icons.fullscreen),
                  tooltip: '全屏',
                  onPressed: onFullScreen,
                ),
              ]),
            ),
          ]),
        ),
      );
}

/// 横屏全屏观看；返回键或右上角按钮回到通话界面，通话不中断
class FullScreenView extends StatefulWidget {
  final VideoTrack track;
  final VoiceCallService call;
  final VoidCallback onExit;
  const FullScreenView({super.key, required this.track, required this.call, required this.onExit});
  @override
  State<FullScreenView> createState() => _FullScreenViewState();
}

class _FullScreenViewState extends State<FullScreenView> {
  @override
  void initState() {
    super.initState();
    SystemChrome.setPreferredOrientations([DeviceOrientation.landscapeLeft, DeviceOrientation.landscapeRight]);
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);
  }

  @override
  void dispose() {
    SystemChrome.setPreferredOrientations([]);
    SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => PopScope(
        canPop: false,
        onPopInvokedWithResult: (didPop, _) {
          if (!didPop) widget.onExit();
        },
        child: Scaffold(
          backgroundColor: Colors.black,
          body: Stack(children: [
            Positioned.fill(child: _ZoomableScreen(key: const ValueKey('full'), track: widget.track)),
            Positioned(
              right: 12,
              top: 12,
              child: Row(children: [
                _SoundButton(widget.call),
                IconButton.filledTonal(
                  icon: Icon(widget.call.muted ? Icons.mic_off : Icons.mic),
                  tooltip: widget.call.muted ? '取消静音' : '静音',
                  onPressed: widget.call.toggleMute,
                ),
                IconButton.filledTonal(
                  icon: const Icon(Icons.fullscreen_exit),
                  tooltip: '退出全屏',
                  onPressed: widget.onExit,
                ),
              ]),
            ),
          ]),
        ),
      );
}
