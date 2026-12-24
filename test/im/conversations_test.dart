// 会话去重与删除：用模拟的 Matrix 服务器，不需要部署 servers/。
import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:synneu_io/features/im/data/contacts_service.dart';
import 'package:synneu_io/features/im/data/matrix_service.dart';
import 'package:synneu_io/features/im/domain/im_models.dart';
import 'package:synneu_io/features/im/presentation/contacts_page.dart';
import 'package:synneu_io/features/im/presentation/im_home_page.dart';
import 'package:synneu_io/features/im/presentation/im_provider.dart';

const me = '@test:x', mac = '@mac:x', qwen = '@qwen:x', voice = '@voice:x';

Map<String, dynamic> member(String uid, String membership, {String? sender, bool direct = false}) => {
      'type': 'm.room.member',
      'state_key': uid,
      'sender': sender ?? uid,
      'content': {'membership': membership, if (direct) 'is_direct': true},
    };

Map<String, dynamic> joined(int created, Map<String, String> others, {String? name, List<(int, String)> msgs = const []}) => {
      'state': {
        'events': [
          {'type': 'm.room.create', 'state_key': '', 'sender': me, 'origin_server_ts': created, 'content': {}},
          if (name != null) {'type': 'm.room.name', 'state_key': '', 'sender': me, 'content': {'name': name}},
          member(me, 'join'),
          for (final MapEntry(:key, :value) in others.entries) member(key, value),
        ],
      },
      'timeline': {
        'events': [
          for (final (t, body) in msgs)
            {
              'type': 'm.room.message',
              'event_id': '\$$created-$t',
              'sender': me,
              'origin_server_ts': t,
              'content': {'msgtype': 'm.text', 'body': body},
            },
        ],
      },
    };

class FakeServer {
  final calls = <String>[];
  final _pending = <Map<String, dynamic>>[];
  Completer<void> _wake = Completer();
  bool Function(String call) fail = (_) => false;
  int _n = 0;

  void push(Map<String, dynamic> rooms) {
    _pending.add({'next_batch': 's${++_n}', 'rooms': rooms});
    if (!_wake.isCompleted) _wake.complete();
  }

  Future<http.Response> handle(http.Request r) async {
    final path = Uri.decodeComponent(r.url.path).replaceFirst('/_matrix/client/v3', '');
    if (path == '/sync') {
      while (_pending.isEmpty) {
        await _wake.future;
        _wake = Completer();
      }
      return http.Response.bytes(utf8.encode(jsonEncode(_pending.removeAt(0))), 200);
    }
    final call = '${r.method} $path';
    calls.add(call);
    if (fail(call)) return http.Response('{"errcode":"M_UNKNOWN","error":"boom"}', 500);
    return http.Response.bytes(
        utf8.encode(jsonEncode(switch (path) {
          '/login' => {'user_id': me, 'access_token': 't', 'device_id': 'd'},
          '/createRoom' => {'room_id': '!created'},
          _ => {'event_id': '\$sent'},
        })),
        200);
  }

  List<String> get writes => calls.where((c) => !c.contains('/login') && !c.contains('account_data')).toList();
}

Future<void> settle() => Future.delayed(const Duration(milliseconds: 30));

void main() {
  late FakeServer hs;
  late MatrixService mx;

  Future<void> withServer(Future<void> Function() body) {
    hs = FakeServer();
    SharedPreferences.setMockInitialValues({});
    return http.runWithClient(() async {
      mx = MatrixService();
      await mx.login(homeserver: 'http://x', rtcAuthUrl: '', username: 'test', password: 'p');
      await body();
    }, () => MockClient(hs.handle));
  }

  test('和同一个人的多个房间合并成一个会话，群组不受影响', () => withServer(() async {
        hs.push({
          'join': {
            '!new': joined(200, {mac: 'join'}, msgs: [(20, 'b'), (40, 'd')]),
            '!old': joined(100, {mac: 'join', voice: 'join'}, msgs: [(10, 'a'), (30, 'c')]),
            '!gone': joined(50, {mac: 'leave'}),
            '!named': joined(300, {mac: 'join'}, name: 'e2e'),
            '!group': joined(60, {mac: 'join', qwen: 'join'}, name: '群'),
            '!shrunk': joined(70, {mac: 'join', qwen: 'leave'}, name: '群2'),
          },
        });
        await settle();
        expect(mx.rooms.map((r) => r.roomId), unorderedEquals(['!old', '!group', '!shrunk']));
        expect(mx.messagesOf('!new').map((m) => m.body), ['a', 'b', 'c', 'd']);
        expect(mx.titleOf(mx.room('!named')!), 'mac');
        expect(await mx.openDirectChat(mac), '!old');
        expect(await mx.createGroup('又一个', [mac, me]), '!old');
        await mx.sendText('!new', 'hi');
        expect(hs.writes.single, startsWith('PUT /rooms/!old/send/'));
      }));

  test('连点两次、同步完成前打开，都只建一个房间', () => withServer(() async {
        final opens = [mx.openDirectChat(qwen), mx.openDirectChat(qwen)];
        await settle();
        expect(hs.writes, isEmpty); // 还不知道有没有旧会话
        hs.push({});
        expect(await Future.wait(opens), ['!created', '!created']);
        expect(await mx.openDirectChat(qwen), '!created');
        expect(hs.writes, ['POST /createRoom']);
      }));

  test('删除会话：退出全部房间，晚到的旧同步不会让它重新出现', () => withServer(() async {
        final rooms = {
          'join': {'!a': joined(1, {mac: 'join'}), '!b': joined(2, {mac: 'join'}), '!g': joined(3, {mac: 'join', qwen: 'join'}, name: '群')},
        };
        hs.push(rooms);
        await settle();
        await mx.deleteConversation('!b');
        expect(hs.writes, unorderedEquals(
            ['POST /rooms/!a/leave', 'POST /rooms/!a/forget', 'POST /rooms/!b/leave', 'POST /rooms/!b/forget']));
        hs.push(rooms);
        await settle();
        expect(mx.rooms.map((r) => r.roomId), ['!g']);
        expect(await mx.openDirectChat(mac), '!created');
      }));

  test('删除失败时会话保留', () => withServer(() async {
        hs.push({'join': {'!a': joined(1, {mac: 'join'})}});
        await settle();
        hs.fail = (c) => c.endsWith('/leave');
        await expectLater(mx.deleteConversation('!a'), throwsA(isA<MatrixException>()));
        expect(mx.rooms.single.roomId, '!a');
      }));

  test('对方删除后：发消息会重新邀请；对方重新发起的私聊自动并入', () => withServer(() async {
        hs.push({
          'join': {'!a': joined(1, {mac: 'leave'})},
          'invite': {
            '!stranger': {'invite_state': {'events': [member(me, 'invite', sender: qwen, direct: true)]}},
          },
        });
        await settle();
        expect(hs.writes, ['POST /join/!stranger']); // 测试阶段不需要加好友，私聊邀请自动接受
        hs.calls.clear();
        await mx.sendText('!a', 'hi');
        expect(hs.writes.first, 'POST /rooms/!a/invite');
        hs.push({
          'invite': {
            '!b': {'invite_state': {'events': [member(me, 'invite', sender: mac, direct: true)]}},
          },
        });
        await settle();
        expect(hs.writes.last, 'POST /join/!b');
      }));

  testWidgets('列表中长按、左滑删除，取消则保留', (tester) => http.runWithClient(() async {
    await tester.runAsync(() => withServer(() async {
          hs.push({
            'join': {'!a': joined(1, {mac: 'join'}, msgs: [(5, 'x')]), '!q': joined(2, {qwen: 'join'}, msgs: [(6, 'y')])},
          });
          await settle();
        }));
    await tester.pumpWidget(ProviderScope(
      overrides: [matrixServiceProvider.overrideWith((ref) => mx)],
      child: const MaterialApp(home: ImHomePage()),
    ));
    await tester.longPress(find.text('mac'));
    await tester.pumpAndSettle();
    expect(find.text('删除和“mac”的会话？'), findsOneWidget);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();
    expect(find.text('mac'), findsOneWidget);

    await tester.drag(find.text('mac'), const Offset(-700, 0));
    await tester.pumpAndSettle();
    await tester.runAsync(() async {
      await tester.tap(find.text('删除'));
      await tester.pump();
      await settle();
    });
    await tester.pumpAndSettle();
    expect(find.text('mac'), findsNothing);
    expect(find.text('qwen'), findsOneWidget);
  }, () => MockClient((r) => hs.handle(r))));

  testWidgets('联系人来自服务器：可搜索，能通话的才有电话图标，失败可重试', (tester) async {
    tester.view.physicalSize = const Size(360, 640);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    var down = true;
    final queries = <String>[];
    const all = [
      {'user_id': '@qwen:x', 'name': '千问', 'ai': true, 'about': '文字聊天', 'call': false},
      {'user_id': '@alice:x', 'name': 'Alice', 'ai': false, 'about': '', 'call': true},
    ];
    await http.runWithClient(() async {
      await tester.pumpWidget(ProviderScope(
        overrides: [
          contactsServiceProvider.overrideWithValue(ContactsService(() async => const ImSession(
              homeserver: 'http://x', rtcAuthUrl: 'http://x', userId: me, accessToken: 't', deviceId: 'd'))),
        ],
        child: const MaterialApp(home: ContactsPage()),
      ));
      await tester.pumpAndSettle();
      expect(find.text('联系人加载失败'), findsOneWidget);
      down = false;
      await tester.tap(find.text('重试'));
      await tester.pumpAndSettle();
      expect(find.text('联系人加载失败'), findsNothing);
      expect(find.text('千问'), findsOneWidget);
      expect(find.byTooltip('和Alice通话'), findsOneWidget);
      expect(find.byTooltip('和千问通话'), findsNothing);
      await tester.enterText(find.byType(TextField), 'ali');
      await tester.pumpAndSettle(const Duration(milliseconds: 300));
      expect(queries.last, 'ali');
      expect(find.text('Alice'), findsOneWidget);
      expect(find.text('千问'), findsNothing);
      expect(tester.takeException(), isNull);
    }, () => MockClient((r) async {
          if (down) return http.Response('{"detail":"unavailable"}', 503);
          expect(r.headers['Authorization'], 'Bearer t');
          final q = r.url.queryParameters['q']!;
          queries.add(q);
          return http.Response.bytes(
              utf8.encode(jsonEncode([for (final c in all) if ('$c'.toLowerCase().contains(q)) c])), 200);
        }));
  });
}
