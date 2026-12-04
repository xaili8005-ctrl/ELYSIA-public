// ignore_for_file: deprecated_member_use, avoid_web_libraries_in_flutter
// dart:html 在当前 SDK 中已标记弃用（官方指向 package:web + dart:js_interop），
// 但对本项目的简单 XHR/WS 用法仍完全可用；迁移 package:web 收益有限。
import 'dart:async';
import 'dart:convert';
import 'dart:html' as html;

import '../config/app_config.dart';
import 'api_client_interface.dart';

/// Web 平台实现：dart:html HttpRequest（XMLHttpRequest）。
class ApiClient extends ApiClientBase {
  ApiClient({AppConfig? config}) : super(config);

  static const Duration _timeout = Duration(seconds: 20);

  @override
  Future<Map<String, dynamic>> health() => _request('GET', '/health');

  @override
  Future<Map<String, dynamic>> status() => _request('GET', '/status');

  @override
  Future<Map<String, dynamic>> memories(String query, {int limit = 5}) =>
      _request(
        'GET',
        '/memories',
        query: <String, String>{'query': query, 'limit': '$limit'},
      );

  @override
  Future<Map<String, dynamic>> chat(String message,
          {String? clientMessageId}) =>
      _request('POST', '/chat', body: <String, dynamic>{
        'message': message,
        if (clientMessageId != null) 'client_message_id': clientMessageId,
      });

  @override
  Future<Map<String, dynamic>> analyzeVideo(String path,
          {String question = ''}) =>
      _request(
        'POST',
        '/video/analyze',
        body: <String, dynamic>{'path': path, 'question': question},
        timeout: const Duration(minutes: 6),
      );

  @override
  Future<Map<String, dynamic>> auditLinkOpen(Map<String, dynamic> payload) =>
      _request('POST', '/links/audit', body: payload);

  Future<Map<String, dynamic>> _request(
    String method,
    String path, {
    Map<String, String>? query,
    Map<String, dynamic>? body,
    Duration timeout = _timeout,
  }) async {
    final uri = config.httpUri(path, query ?? const <String, String>{});
    try {
      final response = await html.HttpRequest.request(
        uri.toString(),
        method: method,
        requestHeaders: <String, String>{
          if (body != null) 'Content-Type': 'application/json',
          ...config.authHeaders,
        },
        sendData: body == null ? null : jsonEncode(body),
      ).timeout(timeout);

      final text = response.responseText ?? '';
      Map<String, dynamic> decoded = const <String, dynamic>{};
      if (text.isNotEmpty) {
        final raw = jsonDecode(text);
        if (raw is Map<String, dynamic>) {
          decoded = raw;
        } else {
          throw ApiException('响应不是 JSON 对象');
        }
      }
      final int status = response.status ?? 0;
      if (status < 200 || status >= 300) {
        final message = decoded['error']?.toString() ?? '请求失败';
        throw ApiException(message, statusCode: status);
      }
      return decoded;
    } on TimeoutException {
      throw ApiException('请求超时（${timeout.inSeconds} 秒）');
    } on html.ProgressEvent {
      // 浏览器网络层失败（断网/拒连/CORS）统一表现为 ProgressEvent
      throw ApiException('无法连接到 ${config.httpAuthority}（请确认后端已启动）');
    } on FormatException {
      throw ApiException('响应不是合法 JSON');
    }
  }
}
