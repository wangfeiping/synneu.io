import 'dart:convert';

import 'package:http/http.dart' as http;

import '../domain/im_models.dart';
import 'matrix_service.dart';

/// 联系人：名单在服务器上维护（rtc-auth 的 /v1/users），App 不内置任何账号。
class ContactsService {
  final Future<ImSession?> Function() _endpoint;
  final Map<String, ImContact> _known = {};

  ContactsService(this._endpoint);

  /// 搜索；空字符串返回全部（AI 在前）
  Future<List<ImContact>> search(String query) async {
    final ep = await _endpoint();
    if (ep == null) throw MatrixException(0, 'M_NOT_READY', '还没有连接上服务器，请稍后再试');
    final http.Response res;
    try {
      res = await http.get(
        Uri.parse('${ep.rtcAuthUrl}/v1/users').replace(queryParameters: {'q': query.trim()}),
        headers: {'Authorization': 'Bearer ${ep.accessToken}'},
      ).timeout(const Duration(seconds: 10));
    } catch (e) {
      throw MatrixException(0, 'M_CONNECTION', MatrixService.describeError(e));
    }
    final body = jsonDecode(utf8.decode(res.bodyBytes));
    if (res.statusCode != 200) {
      throw MatrixException(res.statusCode, 'M_UNKNOWN', '${body is Map ? body['detail'] : body}');
    }
    final list = [for (final j in body as List) ImContact.fromJson(j as Map<String, dynamic>)];
    for (final c in list) {
      _known[c.userId] = c;
    }
    return list;
  }

  /// 按完整用户 ID 查一个联系人；服务器上没有时返回 null
  Future<ImContact?> find(String userId) async {
    final hit = _known[userId];
    if (hit != null) return hit;
    await search(userId);
    return _known[userId];
  }
}
