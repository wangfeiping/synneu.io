import 'dart:ffi';
import 'dart:io';
import 'package:ffi/ffi.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:git2dart/git2dart.dart';
import 'package:path_provider/path_provider.dart';
import 'app/router.dart';
import 'app/theme.dart';
import 'features/im/data/call_audio_capture.dart';
import 'features/im/data/private_ca.dart';
import 'features/im/presentation/im_provider.dart';
import 'features/im/presentation/incoming_call_page.dart';
import 'features/tts/data/tts_foreground_service.dart';

class _ErrorLogger extends ProviderObserver {
  @override
  void didUpdateProvider(
    ProviderBase<Object?> provider,
    Object? previousValue,
    Object? newValue,
    ProviderContainer container,
  ) {
    if (newValue is AsyncError) {
      debugPrint('[Provider] ${provider.name ?? provider.runtimeType}: '
          '${newValue.error}\n${newValue.stackTrace}');
    }
  }
}

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  trustPrivateCa();
  TtsForegroundService.init();
  await CallAudioCapture.load();
  if (Platform.isAndroid) {
    // libgit2 在 Android 上创建临时 pack 文件时依赖 HOME 环境变量。
    // Android 进程默认 HOME 为 "/" (只读根目录)，导致 fetch/push 报
    // "failed to create temporary file '/pack_git2_...': Read-only file system"。
    // 必须在 PlatformSpecific.androidInitialize()（即 git_libgit2_init）之前设置，
    // 因为 libgit2 在首次初始化时读取 HOME。
    final appDir = await getApplicationDocumentsDirectory();
    _setenv('HOME', appDir.path);
    await PlatformSpecific.androidInitialize();
  }
  runApp(ProviderScope(observers: [_ErrorLogger()], child: const SynneuApp()));
}

/// 通过 FFI 调用 POSIX setenv() 设置进程环境变量。
/// Dart 的 Platform.environment 只读，必须走原生调用。
void _setenv(String key, String value) {
  final setenvFn = DynamicLibrary.process().lookupFunction<
      Int32 Function(Pointer<Char>, Pointer<Char>, Int32),
      int Function(Pointer<Char>, Pointer<Char>, int)>('setenv');
  using((arena) {
    setenvFn(
      key.toNativeUtf8(allocator: arena).cast<Char>(),
      value.toNativeUtf8(allocator: arena).cast<Char>(),
      1, // overwrite=1
    );
  });
}

class SynneuApp extends ConsumerStatefulWidget {
  const SynneuApp({super.key});
  @override
  ConsumerState<SynneuApp> createState() => _SynneuAppState();
}

class _SynneuAppState extends ConsumerState<SynneuApp> with WidgetsBindingObserver {
  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this); // 比 Router 先注册，才能先处理返回键
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  /// 响铃时返回键不作用于下面的页面
  @override
  Future<bool> didPopRoute() async => ref.read(personCallServiceProvider).incoming != null;

  @override
  Widget build(BuildContext context) {
    // 打开 App 就连接私有网络（登录过的话），在任何页面都能接到来电
    ref.watch(connectionKeeperProvider.select((_) => 0));
    ref.listen(personCallServiceProvider.select((s) => s.answered), (_, id) {
      if (id != null && router.routerDelegate.currentConfiguration.last.matchedLocation != '/im/call') {
        router.push('/im/call');
      }
    });
    return MaterialApp.router(
      title: 'Synneu',
      theme: lightTheme,
      darkTheme: darkTheme,
      themeMode: ThemeMode.system,
      routerConfig: router,
      builder: (_, child) => IncomingCallLayer(child: child!),
      debugShowCheckedModeBanner: false,
    );
  }
}
