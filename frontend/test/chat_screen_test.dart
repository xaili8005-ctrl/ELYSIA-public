import 'dart:async';

import 'package:elysia_frontend/screens/chat_screen.dart';
import 'package:elysia_frontend/services/api_client.dart';
import 'package:elysia_frontend/services/ws_client.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';

class _FakeWsClient extends WsClient {
  _FakeWsClient({this.isConnected = true});

  final bool isConnected;
  final StreamController<Map<String, dynamic>> _controller =
      StreamController<Map<String, dynamic>>.broadcast();
  String? lastClientMessageId;

  @override
  Stream<Map<String, dynamic>> get messages => _controller.stream;

  @override
  bool get connected => isConnected;

  @override
  Future<void> connect() async {}

  @override
  void sendChat(String message, {String? clientMessageId}) {
    lastClientMessageId = clientMessageId;
  }

  @override
  void requestHistory({int limit = 30}) {}

  @override
  void requestPresentation() {}

  void emit(Map<String, dynamic> data) => _controller.add(data);

  @override
  void dispose() {
    unawaited(_controller.close());
    super.dispose();
  }
}

class _FakeApiClient extends ApiClient {
  final Completer<Map<String, dynamic>> reply =
      Completer<Map<String, dynamic>>();
  String? lastClientMessageId;

  @override
  Future<Map<String, dynamic>> chat(String message,
          {String? clientMessageId}) {
    lastClientMessageId = clientMessageId;
    return reply.future;
  }

  @override
  void close() {}
}

Future<_FakeWsClient> _startWaiting(WidgetTester tester) async {
  final _FakeWsClient ws = _FakeWsClient();
  await tester.pumpWidget(MaterialApp(home: ChatScreen(wsClient: ws)));
  await tester.enterText(find.byType(TextField), '等待历史补回的消息');
  await tester.tap(find.byIcon(Icons.send));
  await tester.pump();
  return ws;
}

IconButton _sendButton(WidgetTester tester) => tester.widget<IconButton>(
      find.byKey(const ValueKey('chat-send-button')),
    );

void _emitAssistantHistory(
  _FakeWsClient ws, {
  required String id,
  String? clientMessageId,
}) {
  ws.emit(<String, dynamic>{
    'type': 'history',
    'data': <String, dynamic>{
      'items': <Map<String, dynamic>>[
        <String, dynamic>{
          'id': id,
          'role': 'assistant',
          'client_message_id': clientMessageId,
          'text': '这是 WS 响应丢失后补回的助手消息',
          'ts': DateTime.now().toIso8601String(),
        },
      ],
    },
  });
}

void main() {
  testWidgets('匹配当前请求的助手历史补回后立即解除输入锁',
      (WidgetTester tester) async {
    final _FakeWsClient ws = await _startWaiting(tester);
    expect(_sendButton(tester).onPressed, isNull);

    _emitAssistantHistory(
      ws,
      id: 'assistant-history-1',
      clientMessageId: ws.lastClientMessageId,
    );
    await tester.pump();

    expect(_sendButton(tester).onPressed, isNotNull);
    await tester.pump(const Duration(seconds: 91));
    expect(find.textContaining('等待回复超时'), findsNothing);
  });

  testWidgets('旧助手历史不得解除当前请求的输入锁',
      (WidgetTester tester) async {
    final _FakeWsClient ws = await _startWaiting(tester);
    expect(_sendButton(tester).onPressed, isNull);

    _emitAssistantHistory(
      ws,
      id: 'old-assistant-history',
      clientMessageId: 'old-client-message',
    );
    await tester.pump();

    expect(_sendButton(tester).onPressed, isNull);
    await tester.pump(const Duration(seconds: 91));
    expect(find.textContaining('等待回复超时'), findsOneWidget);
  });

  testWidgets('HTTP 回退请求也能由匹配的助手历史解锁',
      (WidgetTester tester) async {
    final _FakeWsClient ws = _FakeWsClient(isConnected: false);
    final _FakeApiClient api = _FakeApiClient();
    await tester.pumpWidget(MaterialApp(
      home: ChatScreen(wsClient: ws, apiClient: api),
    ));
    await tester.enterText(find.byType(TextField), 'HTTP 回退等待历史');
    await tester.tap(find.byIcon(Icons.send));
    await tester.pump();
    expect(_sendButton(tester).onPressed, isNull);

    _emitAssistantHistory(
      ws,
      id: 'assistant-http-history',
      clientMessageId: api.lastClientMessageId,
    );
    await tester.pump();

    expect(_sendButton(tester).onPressed, isNotNull);
    api.reply.complete(<String, dynamic>{
      'reply': 'HTTP 最终回复',
      'reply_id': 'assistant-http-history',
      'trust_state': 'CONFIDENT',
      'memories_written': <dynamic>[],
      'model': 'test',
      'fallback': false,
      'notes': <dynamic>[],
      'sources': <dynamic>[],
      'language': <String, dynamic>{},
    });
    await tester.pumpAndSettle();
  });
}
