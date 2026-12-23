// 默认地址（IPv6）不通时换用局域网地址，换用前核对服务器身份。用模拟的网络，不需要部署 servers/。
import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:synneu_io/features/im/data/matrix_service.dart';
import 'package:synneu_io/features/im/domain/im_models.dart';

const v6 = 'http://[2001:db8::1]:50000', lan = 'http://192.168.0.7:50000', lanAuth = 'http://192.168.0.7:50001';

class FakeNet {
  bool v6Up = true;
  bool lanUp = true;
  String lanKey = 'secret'; // 局域网那台设备持有的密钥
  final toLan = <http.Request>[];
  final synced = <String>[];

  Future<http.Response> handle(http.Request r) async {
    final onLan = r.url.host == '192.168.0.7';
    await Future.delayed(const Duration(milliseconds: 2));
    if (!(onLan ? lanUp : v6Up)) {
      throw const SocketException('Connection failed', osError: OSError('Network is unreachable', 101));
    }
    if (r.url.path == '/v1/identity') {
      final nonce = r.url.queryParameters['nonce'];
      return http.Response(
          jsonEncode({'proof': '${Hmac(sha256, utf8.encode(lanKey)).convert(utf8.encode('synneu-identity:$nonce'))}'}), 200);
    }
    if (onLan) toLan.add(r);
    if (r.url.path.endsWith('/sync')) {
      synced.add(onLan ? 'lan' : 'v6');
      await Future.delayed(const Duration(milliseconds: 40));
      if (!(onLan ? lanUp : v6Up)) throw http.ClientException('Connection reset');
      return http.Response('{"next_batch":"s"}', 200);
    }
    return http.Response('{"user_id":"@test:x","access_token":"t","device_id":"d","room_id":"!r"}', 200);
  }
}

Future<void> settle([int ms = 150]) => Future.delayed(Duration(milliseconds: ms));

void main() {
  late FakeNet net;
  late MatrixService mx;

  Future<void> run(Future<void> Function() body) {
    net = FakeNet();
    SharedPreferences.setMockInitialValues({});
    return http.runWithClient(() async {
      mx = MatrixService(
          lan: const LanFallback(primaryHomeserver: v6, homeserver: lan, rtcAuthUrl: lanAuth, identityKey: 'secret'));
      await body();
      mx.dispose();
      await settle(60);
    }, () => MockClient(net.handle));
  }

  Future<void> login([String hs = v6]) =>
      mx.login(homeserver: hs, rtcAuthUrl: 'http://[2001:db8::1]:50001', username: 'test', password: 'p');

  test('IPv6 失效：自动改走局域网，不报错；恢复后切回', () => run(() async {
        await login();
        await settle();
        expect(net.synced.last, 'v6');
        expect(net.toLan, isEmpty);

        net.v6Up = false;
        await settle();
        expect(net.synced.last, 'lan');
        expect(mx.state, ImConnState.online);
        expect(mx.activeSession!.rtcAuthUrl, lanAuth);
        expect(mx.session!.homeserver, v6); // 保存的仍是默认地址

        net.v6Up = true;
        mx.networkChanging();
        await mx.reconnect();
        await settle();
        expect(net.synced.last, 'v6');
      }));

  test('局域网同一 IP 是别人的设备：不发送任何凭据', () => run(() async {
        net.lanKey = 'other';
        await login();
        net.v6Up = false;
        await settle();
        expect(mx.state, ImConnState.error);
        expect(mx.error, contains('没有可用的 IPv6'));
        await expectLater(mx.createGroup('g', const []), throwsA(isA<MatrixException>()));
        expect(net.toLan, isEmpty);

        // 退避等待期间网络恢复：立即重连
        net.v6Up = true;
        await mx.reconnect();
        await settle(60);
        expect(mx.state, ImConnState.online);
        expect(mx.error, isNull);
      }));

  test('使用局域网时换到别处的 Wi-Fi：不再向同一 IP 发送凭据', () => run(() async {
        net.v6Up = false;
        await login();
        await settle();
        expect(net.synced.last, 'lan');
        net.lanKey = 'other';
        await settle(60);
        net.toLan.clear();
        await settle();
        expect(net.toLan, isEmpty);
      }));

  test('IPv6 不通时也能登录；手动填的其他服务器不换线路', () => run(() async {
        net.v6Up = false;
        await login();
        await settle();
        expect(mx.state, ImConnState.online);
        await mx.logout();
        net.toLan.clear();
        await expectLater(login('http://[2001:db8::2]:50000'), throwsA(isA<MatrixException>()));
        net.lanKey = 'other';
        await expectLater(login(), throwsA(isA<MatrixException>()));
        expect(net.toLan, isEmpty); // 密码也没有发出去
      }));

  test('没有发出去的请求换线路后重试', () => run(() async {
        await login();
        await settle(30);
        net.v6Up = false;
        expect(await mx.createGroup('g', const []), '!r');
        expect(net.toLan.where((r) => r.url.path.endsWith('/createRoom')).length, 1);
      }));
}
