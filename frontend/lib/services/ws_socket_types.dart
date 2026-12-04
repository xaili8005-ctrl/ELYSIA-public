/// 一条已建立的 WebSocket 连接的平台中立包装。
abstract class WsConnection {
  /// 服务端下发的文本帧（JSON 字符串）。
  Stream<String> get messages;

  void send(String data);

  Future<void> close();
}

/// 连接失败（含网络错误与超时），message 面向用户展示。
class WsConnectException implements Exception {
  WsConnectException(this.message);

  final String message;

  @override
  String toString() => message;
}
