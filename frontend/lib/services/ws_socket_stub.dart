import 'ws_socket_types.dart';

/// 兜底实现：平台既非 io 也非 html 时的占位。
export 'ws_socket_types.dart' show WsConnection, WsConnectException;

Future<WsConnection?> wsConnect(String url,
        {Map<String, String>? headers, Duration? timeout}) async =>
    throw UnsupportedError('未选择平台实现');
