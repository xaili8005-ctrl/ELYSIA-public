import 'dart:async';
import 'dart:convert';
import 'dart:io';

import '../config/app_config.dart';
import 'api_client_interface.dart';

/// 原生平台（Windows/Android）实现：dart:io HttpClient。
class ApiClient extends ApiClientBase {
  ApiClient({AppConfig? config}) : super(config);

  static const Duration _timeout = Duration(seconds: 20);

  final HttpClient _client = HttpClient();

  @override
  Future<Map<String, dynamic>> health() => _request('GET', '/health');

  @override
  Future<Map<String, dynamic>> status() => _request('GET', '/status');

  @override
  Future<Map<String, dynamic>> selfUpdateRuns() =>
      _request('GET', '/self-update/runs');

  @override
  Future<Map<String, dynamic>> selfUpdateRun(String runId) =>
      _request('GET', '/self-update/runs/$runId');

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
  Future<Map<String, dynamic>> visionSnapshot({String question = ''}) =>
      _request(
        'POST',
        '/vision/snapshot',
        body: <String, dynamic>{'question': question},
        timeout: const Duration(minutes: 3),
      );

  @override
  Future<Map<String, dynamic>> visionWatchStatus() =>
      _request('GET', '/vision/watch/status');

  @override
  Future<Map<String, dynamic>> visionWatchStart({int? maxMinutes}) =>
      _request(
        'POST',
        '/vision/watch/start',
        body: <String, dynamic>{
          if (maxMinutes != null) 'max_minutes': maxMinutes,
        },
      );

  @override
  Future<Map<String, dynamic>> visionWatchStop() =>
      _request('POST', '/vision/watch/stop', body: const <String, dynamic>{});

  @override
  Future<Map<String, dynamic>> visionWatchPreview() =>
      _request('GET', '/vision/watch/preview');

  @override
  Future<Map<String, dynamic>> auditLinkOpen(Map<String, dynamic> payload) =>
      _request('POST', '/links/audit', body: payload);

  @override
  void close() => _client.close(force: true);

  Future<Map<String, dynamic>> _request(
    String method,
    String path, {
    Map<String, String>? query,
    Map<String, dynamic>? body,
    Duration timeout = _timeout,
  }) async {
    try {
      final uri = config.httpUri(path, query ?? const <String, String>{});
      final request = await _client.openUrl(method, uri).timeout(timeout);
      config.authHeaders.forEach((String key, String value) {
        request.headers.set(key, value);
      });
      request.headers.contentType = ContentType.json;
      if (body != null) {
        final List<int> bytes = utf8.encode(jsonEncode(body));
        request.contentLength = bytes.length;
        request.add(bytes);
      }
      final response = await request.close().timeout(timeout);
      final text =
          await response.transform(utf8.decoder).join().timeout(timeout);

      Map<String, dynamic> decoded = const <String, dynamic>{};
      if (response.statusCode < 200 || response.statusCode >= 300) {
        if (text.isNotEmpty) {
          try {
            final raw = jsonDecode(text);
            if (raw is Map<String, dynamic>) {
              decoded = raw;
            }
          } catch (_) {}
        }
        final message = decoded['error']?.toString() ?? '请求失败';
        throw ApiException(message, statusCode: response.statusCode);
      }
      if (text.isNotEmpty) {
        final raw = jsonDecode(text);
        if (raw is Map<String, dynamic>) {
          decoded = raw;
        } else {
          throw ApiException('响应不是 JSON 对象');
        }
      }
      return decoded;
    } on FormatException catch (error) {
      throw ApiException('请求地址或响应格式无效：${error.message}');
    } on TimeoutException {
      throw ApiException('请求超时（${timeout.inSeconds} 秒）');
    } on SocketException catch (error) {
      throw ApiException('无法连接到 ${config.httpAuthority}：${error.message}');
    } on HttpException catch (error) {
      throw ApiException('HTTP 异常：${error.message}');
    }
  }
}
