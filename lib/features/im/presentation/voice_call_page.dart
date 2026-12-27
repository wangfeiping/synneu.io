import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../data/call_audio_capture.dart';
import '../data/voice_call_service.dart';
import 'im_provider.dart';
import 'screen_view.dart';

/// 发起通话前选择模式；取消返回 null。
Future<CallMode?> pickCallMode(BuildContext context) {
  return showModalBottomSheet<CallMode>(
    context: context,
    builder: (ctx) => SafeArea(
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          const ListTile(title: Text('语音通话模式')),
          for (final m in CallMode.values)
            ListTile(
              leading: Icon(m == CallMode.duplex ? Icons.graphic_eq : Icons.record_voice_over_outlined),
              title: Text(m.label),
              subtitle: Text(m.description),
              onTap: () => Navigator.pop(ctx, m),
            ),
        ],
      ),
    ),
  );
}

/// 后台运行（省电策略）：锁屏后通话不中断需要的两项设置。
/// 第一次通话前自动提示一次；之后可从通话页右上角的电池图标再次打开（[force]）。
Future<void> ensureBackgroundAllowed(BuildContext context, {bool force = false}) async {
  if (defaultTargetPlatform != TargetPlatform.android) return;
  const ch = MethodChannel('io.synneu/audio_route');
  const prefKey = 'im.background_prompted';
  Future<Map<Object?, Object?>> status() async =>
      await ch.invokeMapMethod<Object?, Object?>('backgroundStatus') ?? const {};
  try {
    var st = await status();
    final prefs = await SharedPreferences.getInstance();
    final ignoring = st['ignoringBatteryOptimizations'] == true;
    final vendor = st['hasVendorAutoStart'] == true;
    if (!force && (prefs.getBool(prefKey) ?? false)) return;
    if (!force && ignoring && !vendor) return;
    await prefs.setBool(prefKey, true);
    if (!context.mounted) return;
    await showDialog<void>(
      context: context,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setState) {
          final ok = st['ignoringBatteryOptimizations'] == true;
          return AlertDialog(
            title: const Text('锁屏后保持连接'),
            content: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text('手机的省电策略可能在锁屏后暂停 App，导致断线、通话中断。建议完成下面的设置（只需一次）：'),
                const SizedBox(height: 12),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  leading: Icon(ok ? Icons.check_circle : Icons.battery_alert, color: ok ? Colors.green : null),
                  title: const Text('1. 允许后台运行'),
                  subtitle: Text(ok ? '已允许' : '系统会弹窗，点“允许”'),
                  onTap: ok
                      ? null
                      : () async {
                          await ch.invokeMethod('requestIgnoreBatteryOptimizations');
                          // 等用户在系统对话框里操作完回来再刷新状态
                          await Future<void>.delayed(const Duration(seconds: 1));
                          for (var i = 0; i < 20 && ctx.mounted; i++) {
                            await Future<void>.delayed(const Duration(milliseconds: 500));
                            st = await status();
                            if (st['ignoringBatteryOptimizations'] == true) break;
                          }
                          if (ctx.mounted) setState(() {});
                        },
                ),
                if (st['hasVendorAutoStart'] == true)
                  ListTile(
                    contentPadding: EdgeInsets.zero,
                    leading: const Icon(Icons.settings_power),
                    title: const Text('2. 打开自启动 / 省电策略选“无限制”'),
                    subtitle: const Text('跳到系统设置页，找到 Synneu 手动打开（这一项系统不提供申请接口）'),
                    onTap: () => ch.invokeMethod('openAutoStartSettings'),
                  ),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  leading: const Icon(Icons.app_settings_alt),
                  title: Text('${st['hasVendorAutoStart'] == true ? '3' : '2'}. 应用详情（耗电 / 后台限制）'),
                  onTap: () => ch.invokeMethod('openAppDetails'),
                ),
              ],
            ),
            actions: [TextButton(onPressed: () => Navigator.pop(ctx), child: const Text('完成'))],
          );
        },
      ),
    );
  } catch (e) {
    debugPrint('background policy: $e');
  }
}

/// 通话页面：显示 AI 状态（聆听/思考/说话）、实时字幕、静音/外放/挂断。
/// 全双工：AI 说话时你可以直接开口打断它。
class VoiceCallPage extends ConsumerStatefulWidget {
  const VoiceCallPage({super.key});
  @override
  ConsumerState<VoiceCallPage> createState() => _VoiceCallPageState();
}

class _VoiceCallPageState extends ConsumerState<VoiceCallPage> {
  Timer? _ticker;
  bool _full = false; // 画面全屏

  Future<void> _toggleScreen(VoiceCallService call) async {
    final err = await call.setScreen(call.screen == null);
    if (err != null && mounted) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(err), duration: const Duration(seconds: 8)));
    }
  }

  @override
  void initState() {
    super.initState();
    _ticker = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() {});
    });
  }

  @override
  void dispose() {
    _ticker?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final call = ref.watch(voiceCallServiceProvider);
    final cs = Theme.of(context).colorScheme;
    final person = call.personName;

    final (statusText, statusIcon) = switch (call.state) {
      _ when call.inCall && call.reconnecting => ('网络中断，正在重连…', Icons.sync_problem),
      CallState.connecting => ('正在连接…', Icons.sync),
      CallState.waitingAgent when person != null => call.startedAt == null
          ? ('等待对方接听…', Icons.ring_volume)
          : ('对方网络中断，等待重连…', Icons.sync_problem),
      CallState.waitingAgent => ('等待语音助手加入…', Icons.hourglass_top),
      CallState.active => switch (call.agentState) {
          AgentState.listening => ('正在听你说', Icons.hearing),
          AgentState.thinking => ('思考中…', Icons.psychology_outlined),
          AgentState.speaking => (
              call.mode == CallMode.duplex ? '正在说话（可以随时插话）' : '正在说话（可以直接打断）',
              Icons.record_voice_over
            ),
          AgentState.initializing => ('语音助手准备中…', Icons.hourglass_top),
          AgentState.unknown => ('已接通', Icons.call),
        },
      CallState.ended => (call.endNote ?? '通话已结束', Icons.call_end),
      CallState.error => ('通话失败', Icons.error_outline),
      CallState.idle => ('', Icons.call),
    };

    final screen = call.screen;
    if (_full && screen == null) _full = false; // 画面关掉或断线：回到通话界面
    if (_full) {
      return FullScreenView(track: screen!, call: call, onExit: () => setState(() => _full = false));
    }

    return PopScope(
      onPopInvokedWithResult: (didPop, _) {
        if (didPop) call.reset();
      },
      child: Scaffold(
        appBar: AppBar(
          title: Text(person == null ? '语音通话 · ${call.mode.label}' : '语音通话'),
          actions: [
            if (defaultTargetPlatform == TargetPlatform.android)
              IconButton(
                icon: const Icon(Icons.battery_saver_outlined),
                tooltip: '锁屏后保持通话（省电设置）',
                onPressed: () => ensureBackgroundAllowed(context, force: true),
              ),
          ],
        ),
        body: SafeArea(
          child: Column(
            children: [
              if (screen != null)
                ScreenPanel(track: screen, call: call, onFullScreen: () => setState(() => _full = true))
              else ...[
              const SizedBox(height: 24),
              _Pulse(active: call.agentState == AgentState.speaking, child: CircleAvatar(
                radius: 48,
                backgroundColor: cs.primaryContainer,
                child: Icon(statusIcon, size: 44, color: cs.onPrimaryContainer),
              )),
              ],
              const SizedBox(height: 16),
              Text(person ?? call.agentName ?? '语音助手', style: Theme.of(context).textTheme.titleLarge),
              const SizedBox(height: 4),
              Text(statusText, style: TextStyle(color: cs.onSurfaceVariant)),
              if (CallAudioCapture.active && call.inCall)
                Text('录屏可录到对方声音', style: TextStyle(fontSize: 12, color: cs.primary)),
              if (call.startedAt != null && call.inCall)
                Text(_fmtDuration(DateTime.now().difference(call.startedAt!)),
                    style: TextStyle(color: cs.outline, fontFeatures: const [FontFeature.tabularFigures()])),
              if (call.error != null)
                Padding(
                  padding: const EdgeInsets.all(16),
                  child: Text(call.error!, style: TextStyle(color: cs.error), textAlign: TextAlign.center),
                ),
              const SizedBox(height: 12),
              Expanded(child: _Transcripts(items: call.transcripts)),
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 24),
                child: call.inCall
                    ? Row(
                        mainAxisAlignment: MainAxisAlignment.spaceEvenly,
                        children: [
                          RoundCallButton(
                            icon: call.muted ? Icons.mic_off : Icons.mic,
                            label: call.muted ? '已静音' : '静音',
                            onTap: call.toggleMute,
                          ),
                          if (call.screenAvailable)
                            RoundCallButton(
                              icon: call.screenBusy
                                  ? Icons.hourglass_top
                                  : screen == null
                                      ? Icons.desktop_windows_outlined
                                      : Icons.desktop_access_disabled_outlined,
                              label: screen == null ? '看屏幕' : '关闭画面',
                              onTap: () => _toggleScreen(call),
                            ),
                          RoundCallButton(
                            icon: Icons.call_end,
                            label: '挂断',
                            color: Colors.red,
                            onTap: () async {
                              await call.hangUp();
                              if (context.mounted) context.pop();
                            },
                          ),
                          RoundCallButton(
                            icon: _routeIcon(call.route),
                            label: call.route.label,
                            onTap: () => _pickRoute(context, call),
                          ),
                        ],
                      )
                    : FilledButton(onPressed: () => context.pop(), child: const Text('返回')),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

IconData _routeIcon(AudioRoute r) => switch (r) {
      AudioRoute.bluetooth => Icons.bluetooth_audio,
      AudioRoute.bluetoothMedia => Icons.bluetooth_audio,
      AudioRoute.wired => Icons.headphones,
      AudioRoute.speaker => Icons.volume_up,
      AudioRoute.earpiece => Icons.phone_in_talk,
    };

/// 选择声音输出：列出当前可用的设备（蓝牙/有线耳机/外放/听筒）
Future<void> _pickRoute(BuildContext context, VoiceCallService call) async {
  await call.refreshRoutes();
  if (!context.mounted) return;
  final routes = call.routes.isEmpty ? [AudioRoute.speaker, AudioRoute.earpiece] : call.routes;
  final picked = await showModalBottomSheet<AudioRoute>(
    context: context,
    builder: (ctx) => SafeArea(
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          const ListTile(title: Text('声音输出')),
          for (final r in routes)
            ListTile(
              leading: Icon(_routeIcon(r)),
              title: Text(call.routeLabel(r)),
              trailing: r == call.route ? const Icon(Icons.check) : null,
              onTap: () => Navigator.pop(ctx, r),
            ),
          if (!routes.any((r) => r.isHeadset))
            const ListTile(
              dense: true,
              title: Text('没检测到耳机？请确认耳机已连接；蓝牙耳机需要允许“附近的设备”权限，连接后会自动切换。'),
            ),
          if (routes.contains(AudioRoute.bluetoothMedia))
            const ListTile(
              dense: true,
              title: Text('这副蓝牙耳机只连上了媒体音频，通话音频没有连上，所以要用手机麦克风说话。'
                  '想用耳机麦克风：在系统蓝牙设置里打开该耳机的“通话音频”，或断开后重新连接。'),
            ),
        ],
      ),
    ),
  );
  if (picked != null) await call.selectRoute(picked);
}

class _Transcripts extends StatelessWidget {
  final List<CallTranscript> items;
  const _Transcripts({required this.items});

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final list = items.where((t) => t.text.trim().isNotEmpty).toList().reversed.toList();
    return ListView.builder(
      reverse: true,
      padding: const EdgeInsets.symmetric(horizontal: 20),
      itemCount: list.length,
      itemBuilder: (_, i) {
        final t = list[i];
        return Align(
          alignment: t.fromAgent ? Alignment.centerLeft : Alignment.centerRight,
          child: Container(
            margin: const EdgeInsets.symmetric(vertical: 3),
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
            decoration: BoxDecoration(
              color: t.fromAgent ? cs.surfaceContainerHighest : cs.primaryContainer,
              borderRadius: BorderRadius.circular(12),
            ),
            child: Text(t.text, style: TextStyle(color: t.isFinal ? null : cs.onSurfaceVariant)),
          ),
        );
      },
    );
  }
}

class RoundCallButton extends StatelessWidget {
  final IconData icon;
  final String label;
  final VoidCallback onTap;
  final Color? color;
  const RoundCallButton({super.key, required this.icon, required this.label, required this.onTap, this.color});

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Column(mainAxisSize: MainAxisSize.min, children: [
      Material(
        color: color ?? cs.surfaceContainerHighest,
        shape: const CircleBorder(),
        child: InkWell(
          customBorder: const CircleBorder(),
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.all(18),
            child: Icon(icon, size: 28, color: color != null ? Colors.white : cs.onSurface),
          ),
        ),
      ),
      const SizedBox(height: 6),
      Text(label, style: const TextStyle(fontSize: 12)),
    ]);
  }
}

/// AI 说话时头像外圈呼吸动画
class _Pulse extends StatefulWidget {
  final bool active;
  final Widget child;
  const _Pulse({required this.active, required this.child});
  @override
  State<_Pulse> createState() => _PulseState();
}

class _PulseState extends State<_Pulse> with SingleTickerProviderStateMixin {
  late final AnimationController _c =
      AnimationController(vsync: this, duration: const Duration(milliseconds: 900))..repeat(reverse: true);

  @override
  void dispose() {
    _c.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final color = Theme.of(context).colorScheme.primary;
    return AnimatedBuilder(
      animation: _c,
      builder: (_, child) => Container(
        padding: EdgeInsets.all(widget.active ? 6 + 8 * _c.value : 6),
        decoration: BoxDecoration(
          shape: BoxShape.circle,
          color: widget.active ? color.withValues(alpha: 0.15 + 0.15 * (1 - _c.value)) : Colors.transparent,
        ),
        child: child,
      ),
      child: widget.child,
    );
  }
}

String _fmtDuration(Duration d) {
  final m = d.inMinutes.remainder(60).toString().padLeft(2, '0');
  final s = d.inSeconds.remainder(60).toString().padLeft(2, '0');
  return d.inHours > 0 ? '${d.inHours}:$m:$s' : '$m:$s';
}
