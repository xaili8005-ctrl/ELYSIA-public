import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';

import '../config/app_config.dart';
import 'ws_socket.dart';

/// 实时通道连接状态。
enum WsState { disconnected, connecting, connected }

typedef WsConnector = Future<WsConnection?> Function(
  String url, {
  Map<String, String>? headers,
});

/// WebSocket 实时通道客户端（传输层按平台条件导入，状态机平台中立）。
///
/// 后端契约（server/http_api.py）：
///   握手后先收到 {"type": "ready"}
///   {"type": "chat", "message": ...}     → {"type": "chat", reply, ...}
///   {"type": "status"}                   → {"type": "status", "data": {...}}
///   {"type": "memories", "query": ...}   → {"type": "memories", "data": {...}}
///   {"type": "history", "limit": 20}     → {"type": "history", "data": {...}}
///   {"type": "presentation"}             → {"type": "presentation", "data": {...}}
///   {"type": "ping"}                     → {"type": "pong"}
///   服务端主动推送：{"type": "proactive", "reply": ..., "reply_id": ...}（她主动开口）
class WsClient extends ChangeNotifier {
  WsClient({AppConfig? config, WsConnector? connector})
      : _config = config ?? AppConfig.instance,
        _connector = connector ?? wsConnect;

  static const Duration _reconnectBase = Duration(seconds: 3);
  static const Duration _reconnectMax = Duration(seconds: 30);

  final AppConfig _config;
  final WsConnector _connector;
  final StreamController<Map<String, dynamic>> _messages =
      StreamController<Map<String, dynamic>>.broadcast();

  WsConnection? _socket;
  StreamSubscription<String>? _subscription;
  Timer? _reconnectTimer;
  WsState _state = WsState.disconnected;
  String? _lastError;
  bool _manualClose = false;
  bool _disposed = false;
  // 连接尝试序号：配置变更/断开时递增，用于作废仍在途的旧连接
  int _attempt = 0;
  int _failedAttempts = 0;

  Stream<Map<String, dynamic>> get messages => _messages.stream;

  WsState get state => _state;

  String? get lastError => _lastError;

  bool get connected => _state == WsState.connected;

  Future<void> connect() async {
    if (_disposed || _state != WsState.disconnected) {
      return;
    }
    _manualClose = false;
    _reconnectTimer?.cancel();
    final int attempt = ++_attempt;
    _setState(WsState.connecting);
    try {
      // 原生平台经 Authorization 头鉴权（token 不进 URL）；web 由 URL 参数兜底
      final WsConnection? connection =
          await _connector(_config.wsUrl, headers: _config.authHeaders);
      if (_disposed || attempt != _attempt) {
        await connection?.close();
        return;
      }
      if (connection == null) {
        // 测试环境跳过真实连接
        _setState(WsState.disconnected);
        return;
      }
      _socket = connection;
      _lastError = null;
      _setState(WsState.connected);
      _subscription = connection.messages.listen(
        _onData,
        onError: _onError,
        onDone: _onDone,
        cancelOnError: false,
      );
    } catch (error) {
      if (_disposed || attempt != _attempt) {
        return;
      }
      _lastError = _describe(error);
      _setState(WsState.disconnected);
      _scheduleReconnect();
    }
  }

  void disconnect() {
    _manualClose = true;
    _failedAttempts = 0;
    _reconnectTimer?.cancel();
    _attempt++; // 作废在途连接，避免旧配置的回调用新状态覆盖界面
    _subscription?.cancel();
    _subscription = null;
    _socket?.close();
    _socket = null;
    _setState(WsState.disconnected);
  }

  void sendChat(String message, {String? clientMessageId}) =>
      _send(<String, dynamic>{
        'type': 'chat',
        'message': message,
        if (clientMessageId != null) 'client_message_id': clientMessageId,
      });

  void requestStatus() => _send(<String, dynamic>{'type': 'status'});

  void requestHistory({int limit = 30}) =>
      _send(<String, dynamic>{'type': 'history', 'limit': limit});

  /// 拉取表现状态（情绪/动作），供立绘与语音层使用。
  void requestPresentation() =>
      _send(<String, dynamic>{'type': 'presentation'});

  void requestMemories(String query, {int limit = 5}) => _send(
        <String, dynamic>{'type': 'memories', 'query': query, 'limit': limit},
      );

  void ping() => _send(<String, dynamic>{'type': 'ping'});

  void _send(Map<String, dynamic> payload) {
    final WsConnection? socket = _socket;
    if (socket == null || _state != WsState.connected) {
      return;
    }
    try {
      socket.send(jsonEncode(payload));
    } catch (_) {}
  }

  void _onData(String data) {
    try {
      final decoded = jsonDecode(data);
      if (decoded is Map<String, dynamic>) {
        if (!const {'ready', 'ping', 'pong'}.contains(decoded['type'])) {
          _failedAttempts = 0;
        }
        _messages.add(decoded);
      }
    } on FormatException {
      // 忽略非 JSON 文本帧
    }
  }

  void _onError(Object error) {
    _lastError = _describe(error);
    _closeSocket();
    _setState(WsState.disconnected);
    _scheduleReconnect();
  }

  void _onDone() {
    _closeSocket();
    _setState(WsState.disconnected);
    _scheduleReconnect();
  }

  void _closeSocket() {
    final WsConnection? socket = _socket;
    _subscription?.cancel();
    _subscription = null;
    _socket = null;
    if (socket != null) {
      unawaited(socket.close());
    }
  }

  void _scheduleReconnect() {
    if (_disposed || _manualClose) {
      return;
    }
    // 指数退避：3s → 6s → 12s → 24s → 30s 封顶，收到有效消息后归零
    final int shift = _failedAttempts > 4 ? 4 : _failedAttempts;
    Duration delay = _reconnectBase * (1 << shift);
    if (delay > _reconnectMax) {
      delay = _reconnectMax;
    }
    _failedAttempts++;
    _reconnectTimer?.cancel();
    _reconnectTimer = Timer(delay, () {
      if (!_disposed) {
        connect();
      }
    });
  }

  void _setState(WsState next) {
    if (_disposed) {
      return;
    }
    _state = next;
    notifyListeners();
  }

  String _describe(Object error) => error.toString();

  @override
  void dispose() {
    _disposed = true;
    _reconnectTimer?.cancel();
    _subscription?.cancel();
    _socket?.close();
    _socket = null;
    _messages.close();
    super.dispose();
  }
}
