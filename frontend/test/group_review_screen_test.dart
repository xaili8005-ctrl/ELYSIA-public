import 'dart:async';

import 'package:elysia_frontend/screens/group_review_screen.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';

void main() {
  Future<void> enterToken(WidgetTester tester) async {
    await tester.enterText(find.byType(TextField), '1234567890123456');
    await tester.tap(find.byIcon(Icons.login));
    await tester.pump();
  }

  testWidgets('旧请求不能覆盖新 tab 的最新结果', (WidgetTester tester) async {
    final Completer<Map<String, dynamic>> materials =
        Completer<Map<String, dynamic>>();
    final Completer<Map<String, dynamic>> policies =
        Completer<Map<String, dynamic>>();
    final List<String> paths = <String>[];
    await tester.pumpWidget(MaterialApp(
      home: GroupReviewScreen(
        requestHandler: (String method, String path,
            {Map<String, dynamic>? body}) async {
          paths.add(path);
          if (path.contains('/materials')) return materials.future;
          if (path.contains('/policies')) return policies.future;
          return <String, dynamic>{'items': <dynamic>[]};
        },
      ),
    ));

    await enterToken(tester);
    expect(paths.where((path) => path.contains('/materials')), hasLength(1));
    await tester.tap(find.text('群策略'));
    await tester.pump();
    expect(paths.where((path) => path.contains('/policies')), hasLength(1));

    policies.complete(<String, dynamic>{
      'items': <Map<String, dynamic>>[
        <String, dynamic>{
          'group_key': 'new-policy',
          'policy_version': 2,
          'enabled': 1,
          'revoked_at': null,
        },
      ],
    });
    await tester.pump();
    materials.complete(<String, dynamic>{
      'items': <Map<String, dynamic>>[
        <String, dynamic>{
          'id': 'stale-material',
          'version': 1,
          'status': 'PENDING_REVIEW',
          'group_key': 'old-group',
          'draft': <String, dynamic>{
            'title': 'stale-material-title',
            'statement': 'stale statement',
            'confidence': 0.2,
          },
        },
      ],
    });
    await tester.pumpAndSettle();

    expect(find.text('new-policy'), findsOneWidget);
    expect(find.text('stale-material-title'), findsNothing);

    await tester.tap(find.text('材料'));
    await tester.pumpAndSettle();
    expect(find.byType(LinearProgressIndicator), findsNothing);
    final IconButton refresh = tester.widget<IconButton>(
      find.ancestor(
        of: find.byIcon(Icons.refresh),
        matching: find.byType(IconButton),
      ),
    );
    expect(refresh.onPressed, isNotNull);
  });

  testWidgets('材料操作后的加载期间 busy 不会被操作收尾提前清除',
      (WidgetTester tester) async {
    final Completer<Map<String, dynamic>> initialLoad =
        Completer<Map<String, dynamic>>();
    final Completer<Map<String, dynamic>> action =
        Completer<Map<String, dynamic>>();
    final Completer<Map<String, dynamic>> reload =
        Completer<Map<String, dynamic>>();
    var materialLoads = 0;
    await tester.pumpWidget(MaterialApp(
      home: GroupReviewScreen(
        requestHandler: (String method, String path,
            {Map<String, dynamic>? body}) async {
          if (method == 'GET' && path.contains('/materials')) {
            materialLoads++;
            return materialLoads == 1 ? initialLoad.future : reload.future;
          }
          if (method == 'POST' && path.endsWith('/decision')) {
            return action.future;
          }
          return <String, dynamic>{'items': <dynamic>[]};
        },
      ),
    ));

    await enterToken(tester);
    initialLoad.complete(<String, dynamic>{
      'items': <Map<String, dynamic>>[
        <String, dynamic>{
          'id': 'action-material',
          'version': 1,
          'status': 'PENDING_REVIEW',
          'group_key': 'action-group',
          'draft': <String, dynamic>{
            'title': 'action-material-title',
            'statement': 'action statement',
            'confidence': 0.2,
          },
        },
      ],
    });
    await tester.pumpAndSettle();
    await tester.tap(find.text('批准'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('确认'));
    await tester.pump();

    action.complete(<String, dynamic>{'ok': true});
    await tester.pump();
    expect(materialLoads, 2);
    expect(find.byType(LinearProgressIndicator), findsOneWidget);

    reload.complete(<String, dynamic>{'items': <dynamic>[]});
    await tester.pumpAndSettle();
    expect(find.byType(LinearProgressIndicator), findsNothing);
  });

  testWidgets('通用请求异常映射为错误状态', (WidgetTester tester) async {
    await tester.pumpWidget(MaterialApp(
      home: GroupReviewScreen(
        requestHandler: (String method, String path,
            {Map<String, dynamic>? body}) async {
          throw Exception('boom');
        },
      ),
    ));

    await enterToken(tester);
    await tester.pumpAndSettle();

    expect(find.textContaining('审阅请求失败'), findsOneWidget);
  });
}
