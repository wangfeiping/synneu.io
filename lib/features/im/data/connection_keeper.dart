import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter/widgets.dart';
import 'package:permission_handler/permission_handler.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'matrix_service.dart';

/// 登录期间保持连接：
/// - Android 前台服务（ConnectionService.kt），锁屏后 App 不被暂停；
/// - 网络变化、回到前台时立即重连，不等退避时间。
class ConnectionKeeper extends ChangeNotifier with WidgetsBindingObserver {
  static const _channel = MethodChannel('io.synneu/connection');
  static const _prefsKey = 'im.keep_alive';

  final MatrixService _mx;
  final VoidCallback? onNetworkChanged; // 通话中的电话也要换地址
  bool _enabled = true;
  bool _running = false;
  Future<void> _pending = Future.value();
  Timer? _debounce;

  ConnectionKeeper(this._mx, {this.onNetworkChanged}) {
    WidgetsBinding.instance.addObserver(this);
    _channel.setMethodCallHandler((call) async {
      if (call.method == 'networkChanged') _onNetworkChanged();
    });
    _mx.addListener(_apply);
    _load();
  }

  /// 锁屏后保持连接（菜单里的开关），默认打开
  bool get enabled => _enabled;

  Future<void> _load() async {
    _enabled = (await SharedPreferences.getInstance()).getBool(_prefsKey) ?? true;
    notifyListeners();
    _apply();
  }

  Future<void> setEnabled(bool value) async {
    _enabled = value;
    notifyListeners();
    _apply();
    await (await SharedPreferences.getInstance()).setBool(_prefsKey, value);
  }

  void _apply() => _pending = _pending.then((_) => _update());

  Future<void> _update() async {
    if (defaultTargetPlatform != TargetPlatform.android) return;
    final want = _enabled && _mx.session != null;
    if (want == _running) return;
    // Android 12+ 只能在前台启动；失败时等回到前台再试
    if (want && WidgetsBinding.instance.lifecycleState != AppLifecycleState.resumed) return;
    try {
      if (want) await Permission.notification.request(); // 拒绝也能保活，只是看不到通知
      await _channel.invokeMethod<void>(want ? 'start' : 'stop');
      _running = want;
    } catch (e) {
      debugPrint('connection service: $e');
    }
  }

  /// 换网时系统会连续通知几次，合并成一次重连
  void _onNetworkChanged() {
    _mx.networkChanging();
    _debounce?.cancel();
    _debounce = Timer(const Duration(milliseconds: 500), () {
      _mx.reconnect();
      onNetworkChanged?.call();
    });
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state != AppLifecycleState.resumed) return;
    _apply();
    if (_mx.state == ImConnState.error) _mx.reconnect();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _mx.removeListener(_apply);
    _channel.setMethodCallHandler(null);
    _debounce?.cancel();
    super.dispose();
  }
}
