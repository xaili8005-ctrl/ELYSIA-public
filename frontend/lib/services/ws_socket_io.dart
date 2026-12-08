import 'dart:async';
import 'dart:io';

import 'ws_socket_types.dart';

export 'ws_socket_types.dart' show WsConnection, WsConnectException;

const bool _realConnectionsInTests =
    bool.fromEnvironment('ELYSIA_WS_REAL_TEST');

/// 原生平台（Windows/Android）实现：dart:io WebSocket。
class _IoWsConnection implements WsConnection {
  _IoWsConnection(this._socket);

  final WebSocket _socket;

  @override
  Stream<String> get messages =>
      _socket.where((Object? event) => event is String).cast<String>();

  @override
  void send(String data) => _socket.add(data);

  @override
  Future<void> close() => _socket.close();
}

Future<WsConnection?> wsConnect(String url,
    {Map<String, String>? headers, Duration? timeout}) async {
  // 普通 widget 测试跳过真实连接；显式 define 时才运行本地集成测试。
  if (Platform.environment.containsKey('FLUTTER_TEST') &&
      !_realConnectionsInTests) {
    return null;
  }
  final Duration limit = timeout ?? const Duration(seconds: 10);
  // 原生平台鉴权走 Authorization 头：token 不进 URL，
  // 避免落入服务端日志 / 代理日志（web 平台无法带自定义头，仍走 URL 参数）
  final Uri uri = Uri.parse(url).replace(query: '');
  final Map<String, String>? extraHeaders =
      (headers == null || headers.isEmpty) ? null : headers;
  try {
    final WebSocket socket =
        await WebSocket.connect(uri.toString(), headers: extraHeaders)
            .timeout(limit);
    return _IoWsConnection(socket);
  } on TimeoutException {
    throw WsConnectException('连接超时（${limit.inSeconds} 秒）');
  } on SocketException catch (error) {
    throw WsConnectException('无法连接到服务（${error.message}）');
  } on WebSocketException catch (error) {
    // 升级被拒时 dart:io 不暴露状态码：用一次 /status 探测区分
    // 「token 无效」与「服务/路径异常」，好让界面给出可操作的提示
    if (extraHeaders != null && await _authRejected(uri, extraHeaders)) {
      throw WsConnectException('实时通道鉴权失败：token 无效，请在「连接设置」中更新');
    }
    throw WsConnectException(error.message);
  }
}

/// 握手失败后探测鉴权：仅 401 视为 token 问题，其余错误保持原始信息。
Future<bool> _authRejected(Uri wsUri, Map<String, String> headers) async {
  final HttpClient client = HttpClient()
    ..connectionTimeout = const Duration(seconds: 3);
  try {
    final Uri probe = Uri(
      scheme: wsUri.scheme == 'wss' ? 'https' : 'http',
      host: wsUri.host,
      port: wsUri.port,
      path: '/status',
    );
    final HttpClientRequest request = await client
        .getUrl(probe)
        .timeout(const Duration(seconds: 3));
    headers.forEach((String key, String value) {
      request.headers.set(key, value);
    });
    final HttpClientResponse response =
        await request.close().timeout(const Duration(seconds: 3));
    await response.drain<void>();
    return response.statusCode == 401;
  } catch (_) {
    return false;
  } finally {
    client.close(force: true);
  }
}
