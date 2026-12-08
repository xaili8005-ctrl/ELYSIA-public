// ignore_for_file: deprecated_member_use, avoid_web_libraries_in_flutter
// dart:html 在当前 SDK 中已标记弃用（官方指向 package:web + dart:js_interop），
// 但对本项目的简单 XHR/WS 用法仍完全可用；迁移 package:web 收益有限。
import 'dart:async';
import 'dart:html' as html;

import 'ws_socket_types.dart';

export 'ws_socket_types.dart' show WsConnection, WsConnectException;

/// Web 平台实现：dart:html WebSocket（浏览器原生 WS，不受 CORS 限制）。
class _WebWsConnection implements WsConnection {
  _WebWsConnection(this._socket) {
    _msgSub = _socket.onMessage.listen((html.MessageEvent event) {
      if (!_controller.isClosed && event.data is String) {
        _controller.add(event.data as String);
      }
    });
    _errSub = _socket.onError.listen((html.Event event) {
      if (!_controller.isClosed) {
        _controller.addError(event);
      }
    });
    _closeSub = _socket.onClose.listen((html.CloseEvent _) {
      if (!_controller.isClosed) {
        unawaited(_controller.close());
      }
    });
  }

  final html.WebSocket _socket;
  late final StreamSubscription<html.MessageEvent> _msgSub;
  late final StreamSubscription<html.Event> _errSub;
  late final StreamSubscription<html.CloseEvent> _closeSub;
  final StreamController<String> _controller =
      StreamController<String>.broadcast();

  @override
  Stream<String> get messages => _controller.stream;

  @override
  void send(String data) => _socket.send(data);

  @override
  Future<void> close() async {
    await _msgSub.cancel();
    await _errSub.cancel();
    await _closeSub.cancel();
    if (_controller.isClosed) return;
    _socket.close();
    await _controller.close();
  }
}

/// [headers] 仅为与 io 实现保持签名一致：浏览器 WS 不支持自定义头，
/// 鉴权由调用方通过 URL 查询参数携带（AppConfig.wsUrl）。
Future<WsConnection?> wsConnect(String url,
    {Map<String, String>? headers, Duration? timeout}) async {
  final Duration limit = timeout ?? const Duration(seconds: 10);
  final html.WebSocket socket = html.WebSocket(url);
  try {
    // 构造即开始连接；成功触发 onOpen，失败走 onError/onClose（此处用超时兜底）
    final completer = Completer<void>();
    late final StreamSubscription<html.Event> openSub;
    late final StreamSubscription<html.Event> errorSub;
    late final StreamSubscription<html.CloseEvent> closeSub;
    void cleanup() {
      openSub.cancel();
      errorSub.cancel();
      closeSub.cancel();
    }
    openSub = socket.onOpen.listen((_) {
      cleanup();
      if (!completer.isCompleted) {
        completer.complete();
      }
    });
    errorSub = socket.onError.listen((_) {
      cleanup();
      if (!completer.isCompleted) {
        completer.completeError(
          WsConnectException('无法连接到服务（请确认后端已启动）'),
        );
      }
    });
    closeSub = socket.onClose.listen((_) {
      cleanup();
      if (!completer.isCompleted) {
        completer.completeError(
          WsConnectException('无法连接到服务（请确认后端已启动）'),
        );
      }
    });
    await completer.future.timeout(limit);
    return _WebWsConnection(socket);
  } on TimeoutException {
    socket.close();
    throw WsConnectException('连接超时（${limit.inSeconds} 秒）');
  } on WsConnectException {
    socket.close();
    rethrow;
  } catch (error) {
    socket.close();
    throw WsConnectException('无法连接到服务（请确认后端已启动）');
  }
}
