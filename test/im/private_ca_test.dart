// 自己的根证书：信任它签发的证书，其余照常拒绝。用 openssl 现场生成证书，不需要部署 servers/。
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:synneu_io/features/im/data/matrix_service.dart';
import 'package:synneu_io/features/im/data/private_ca.dart';
import 'package:synneu_io/features/im/domain/im_models.dart';

void main() {
  late Directory dir;
  String f(String name) => '${dir.path}/$name';

  void openssl(List<String> args) {
    final r = Process.runSync('openssl', args);
    if (r.exitCode != 0) throw Exception(r.stderr);
  }

  void makeCa(String name) => openssl(['req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
        '-keyout', f('$name.key'), '-out', f('$name.crt'), '-days', '2', '-subj', '/CN=$name']);

  void sign(String ca, String name, String san) {
    openssl(['req', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
        '-keyout', f('$name.key'), '-out', f('$name.csr'), '-subj', '/CN=$name']);
    File(f('$name.ext')).writeAsStringSync('subjectAltName=$san');
    openssl(['x509', '-req', '-in', f('$name.csr'), '-CA', f('$ca.crt'), '-CAkey', f('$ca.key'), '-set_serial', '1',
        '-days', '2', '-extfile', f('$name.ext'), '-out', f('$name.crt')]);
  }

  Future<HttpServer> serve(String cert, [Object? address]) async {
    final s = await HttpServer.bindSecure(address ?? InternetAddress.loopbackIPv4, 0,
        SecurityContext()..useCertificateChain(f('$cert.crt'))..usePrivateKey(f('$cert.key')));
    s.listen((r) async {
      if (WebSocketTransformer.isUpgradeRequest(r)) {
        (await WebSocketTransformer.upgrade(r)).add('hi');
      } else {
        r.response.write('ok');
        await r.response.close();
      }
    }, onError: (_) {}); // 客户端拒绝证书时握手失败
    addTearDown(() => s.close(force: true));
    return s;
  }

  setUpAll(() {
    HttpOverrides.global = null; // flutter_test 默认拦截真实网络
    dir = Directory.systemTemp.createTempSync('synneu-ca-');
    makeCa('ours');
    makeCa('other');
    sign('ours', 'good', 'IP:127.0.0.1,IP:::1');
    sign('ours', 'wrongip', 'IP:192.0.2.1');
    sign('other', 'foreign', 'IP:127.0.0.1');
  });
  tearDownAll(() => dir.deleteSync(recursive: true));

  test('没有根证书时拒绝；加上后 HTTPS 和 WSS 可用；别人签发的、地址不符的仍然拒绝', () async {
    final good = await serve('good');
    final url = Uri.parse('https://127.0.0.1:${good.port}/');
    await expectLater(http.get(url), throwsA(isA<HandshakeException>()));

    trustPrivateCa('不是证书'); // 不抛异常
    trustPrivateCa(base64Encode(File(f('ours.crt')).readAsBytesSync()));

    expect((await http.get(url)).body, 'ok');
    final ws = await WebSocket.connect('wss://127.0.0.1:${good.port}/rtc');
    expect(await ws.first, 'hi');
    final v6 = await serve('good', InternetAddress.loopbackIPv6);
    expect((await http.get(Uri.parse('https://[::1]:${v6.port}/'))).body, 'ok');

    for (final bad in ['foreign', 'wrongip']) {
      final s = await serve(bad);
      Object? error;
      try {
        await http.get(Uri.parse('https://127.0.0.1:${s.port}/'));
      } catch (e) {
        error = e;
      }
      expect(error, isA<HandshakeException>(), reason: bad);
      expect(MatrixService.describeError(error!), contains('证书不受信任'));
    }
  });

  group('以前用 HTTP 登录的会话', () {
    const hs = 'https://[2001:db8::1]:50010', auth = 'https://[2001:db8::1]:50011';

    Future<ImSession?> restored(String saved, {String now = hs}) async {
      SharedPreferences.setMockInitialValues({
        'im_session': jsonEncode({
          'homeserver': saved, 'rtcAuthUrl': 'http://old:50001', 'userId': '@a:x', 'accessToken': 't', 'deviceId': 'd',
        })
      });
      ImSession? s;
      await http.runWithClient(() async {
        final mx = MatrixService(
            homeserver: now,
            rtcAuthUrl: auth,
            lan: LanFallback(primaryHomeserver: now, homeserver: 'https://192.168.0.7:50010', rtcAuthUrl: 'https://192.168.0.7:50011', identityKey: 'k'));
        await mx.restore();
        s = mx.session;
        mx.dispose();
      }, () => MockClient((_) async => http.Response('{"next_batch":"s"}', 200)));
      return s;
    }

    test('同一台服务器改用 HTTPS，保留登录并存下来', () async {
      for (final old in ['http://[2001:db8::1]:50000', 'http://192.168.0.7:50000']) {
        final s = await restored(old);
        expect((s!.homeserver, s.rtcAuthUrl, s.accessToken), (hs, auth, 't'));
        final p = await SharedPreferences.getInstance();
        expect(jsonDecode(p.getString('im_session')!)['homeserver'], hs);
      }
    });

    test('其他服务器、没有 HTTPS 的包不变', () async {
      expect((await restored('http://example.com:50000'))!.homeserver, 'http://example.com:50000');
      expect((await restored('http://[2001:db8::1]:50000', now: 'http://[2001:db8::1]:50000'))!.homeserver, 'http://[2001:db8::1]:50000');
    });
  });
}
