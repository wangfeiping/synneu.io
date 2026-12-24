import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../data/person_call_service.dart';
import 'im_provider.dart';
import 'voice_call_page.dart';

/// 响铃时把来电页面盖在整个 App 上面。
///
/// 不用路由：App 在后台时不绘制界面，从通知上拒接、接听后，打开和关闭页面的顺序会乱；
/// 这里只看当前是否在响铃，不会留下多余的来电页面。
class IncomingCallLayer extends ConsumerWidget {
  final Widget child;
  const IncomingCallLayer({super.key, required this.child});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final incoming = ref.watch(personCallServiceProvider.select((s) => s.incoming));
    ref.listen(personCallServiceProvider.select((s) => s.incoming), (_, i) {
      if (i != null) FocusManager.instance.primaryFocus?.unfocus(); // 收起键盘，免得挡住按钮
    });
    return Stack(children: [
      child,
      if (incoming != null) Positioned.fill(child: _IncomingCallPage(incoming)),
    ]);
  }
}

class _IncomingCallPage extends ConsumerWidget {
  final IncomingCall call;
  const _IncomingCallPage(this.call);

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final calls = ref.read(personCallServiceProvider);
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: Column(
            children: [
              const Spacer(),
              CircleAvatar(
                radius: 56,
                backgroundColor: cs.primaryContainer,
                child: Icon(Icons.person, size: 56, color: cs.onPrimaryContainer),
              ),
              const SizedBox(height: 20),
              Text(call.name, style: Theme.of(context).textTheme.headlineSmall),
              const SizedBox(height: 4),
              Text(call.peer, style: TextStyle(color: cs.outline)),
              const SizedBox(height: 8),
              const Text('邀请你语音通话'),
              const Spacer(flex: 2),
              Row(
                mainAxisAlignment: MainAxisAlignment.spaceEvenly,
                children: [
                  RoundCallButton(icon: Icons.call_end, label: '拒接', color: Colors.red, onTap: calls.reject),
                  RoundCallButton(icon: Icons.call, label: '接听', color: Colors.green, onTap: calls.accept),
                ],
              ),
              const SizedBox(height: 48),
            ],
          ),
        ),
      ),
    );
  }
}
