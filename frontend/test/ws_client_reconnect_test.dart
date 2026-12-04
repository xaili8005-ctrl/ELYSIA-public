import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:elysia_frontend/config/app_config.dart';
import 'package:elysia_frontend/services/ws_client.dart';
import 'package:elysia_frontend/services/ws_socket_types.dart';
import 'package:flutter_test/flutter_test.dart';

const bool _realConnectionsInTests =
    bool.fromEnvironment('ELYSIA_WS_REAL_TEST');

class _FakeWsConnection implements WsConnection {
  final StreamController<String> _controller =
      StreamController<String>.broadcast();
  bool _closed = false;

  @override
  Stream<String> get messages => _controller.stream;

  @override
  void send(String data) {}

  void emit(String data) {
    if (!_closed) _controller.add(data);
  }

  @override
  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    await _controller.close();
  }
}

void main() {
  testWidgets('传输层立即断开时退避按 3→6→12 秒增长', (tester) async {
    final connections = <_FakeWsConnection>[];
    final client = WsClient(
      config: AppConfig.instance,
      connector: (String url, {Map<String, String>? headers}) async {
        final connection = _FakeWsConnection();
        connections.add(connection);
        return connection;
      },
    );
    addTearDown(() async {
      client.disconnect();
      client.dispose();
      for (final connection in connections) {
        await connection.close();
      }
    });

    await client.connect();
    await tester.pump();
    expect(connections, hasLength(1));

    connections[0].emit(jsonEncode({'type': 'ready'}));
    await connections[0].close();
    await tester.pump();
    await tester.pump(const Duration(seconds: 2));
    expect(connections, hasLength(1));
    await tester.pump(const Duration(seconds: 1));
    await tester.pump();
    expect(connections, hasLength(2));

    connections[1].emit(jsonEncode({'type': 'ping'}));
    await connections[1].close();
    await tester.pump();
    await tester.pump(const Duration(seconds: 3));
    expect(connections, hasLength(2));
    await tester.pump(const Duration(seconds: 3));
    await tester.pump();
    expect(connections, hasLength(3));

    connections[2].emit(jsonEncode({'type': 'pong'}));
    await connections[2].close();
    await tester.pump();
    await tester.pump(const Duration(seconds: 6));
    expect(connections, hasLength(3));
    await tester.pump(const Duration(seconds: 6));
    await tester.pump();
    expect(connections, hasLength(4));
  });

  testWidgets('收到有效服务端消息后退避重新从 3 秒开始', (tester) async {
    final connections = <_FakeWsConnection>[];
    final client = WsClient(
      config: AppConfig.instance,
      connector: (String url, {Map<String, String>? headers}) async {
        final connection = _FakeWsConnection();
        connections.add(connection);
        return connection;
      },
    );
    addTearDown(() async {
      client.disconnect();
      client.dispose();
      for (final connection in connections) {
        await connection.close();
      }
    });

    await client.connect();
    await tester.pump();
    await connections[0].close();
    await tester.pump();
    await tester.pump(const Duration(seconds: 3));
    await tester.pump();
    expect(connections, hasLength(2));

    connections[1].emit(jsonEncode({'type': 'status', 'data': {}}));
    await tester.pump();
    await connections[1].close();
    await tester.pump();
    await tester.pump(const Duration(seconds: 2));
    expect(connections, hasLength(2));
    await tester.pump(const Duration(seconds: 1));
    await tester.pump();
    expect(connections, hasLength(3));
  });

  test('服务端主动断开后客户端自动重连', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final sockets = <WebSocket>[];
    var connections = 0;
    server.listen((request) async {
      final socket = await WebSocketTransformer.upgrade(request);
      sockets.add(socket);
      connections++;
      socket.add(jsonEncode({'type': 'ready'}));
      if (connections == 1) {
        await Future<void>.delayed(const Duration(milliseconds: 100));
        await socket.close();
      }
    });

    final config = AppConfig.instance;
    final previousHost = config.host;
    final previousPort = config.port;
    final previousToken = config.token;
    final previousTls = config.useTls;
    config.host = '127.0.0.1';
    config.port = server.port;
    config.token = '';
    config.useTls = false;
    final client = WsClient(config: config);

    try {
      await client.connect();
      await _waitUntil(() => connections >= 1 && client.connected);
      expect(connections, 1);

      await _waitUntil(() => connections >= 2 && client.connected);
      expect(connections, greaterThanOrEqualTo(2));
      expect(client.lastError, isNull);
    } finally {
      client.disconnect();
      client.dispose();
      for (final socket in sockets) {
        await socket.close();
      }
      await server.close(force: true);
      config.host = previousHost;
      config.port = previousPort;
      config.token = previousToken;
      config.useTls = previousTls;
    }
  },
      skip: !_realConnectionsInTests
          ? '需要 --dart-define=ELYSIA_WS_REAL_TEST=true'
          : false,
      timeout: const Timeout(Duration(seconds: 20)));
}

Future<void> _waitUntil(bool Function() condition) async {
  final deadline = DateTime.now().add(const Duration(seconds: 12));
  while (!condition()) {
    if (DateTime.now().isAfter(deadline)) {
      throw StateError('等待 WebSocket 状态超时');
    }
    await Future<void>.delayed(const Duration(milliseconds: 50));
  }
}
