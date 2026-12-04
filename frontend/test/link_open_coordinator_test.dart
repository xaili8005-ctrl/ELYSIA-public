import 'dart:async';

import 'package:elysia_frontend/security/link_open_coordinator.dart';
import 'package:flutter/gestures.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';

const String _issuedProposalId = 'lop_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';

void main() {
  group('LinkSecurityPolicy', () {
    test('普通 HTTPS 链接未命中风险规则', () {
      final LinkReview review = LinkSecurityPolicy.review(
        'https://example.com/articles/elysia',
      );

      expect(review.blocked, isFalse);
      expect(review.risk, LinkRisk.low);
      expect(review.reasons, isEmpty);
      expect(review.uri.toString(), 'https://example.com/articles/elysia');
    });

    test('HTTP、短链和 Punycode 域名需要确认', () {
      for (final String url in <String>[
        'http://example.com/path',
        'https://bit.ly/example',
        'https://xn--e1afmkfd.xn--p1ai/path',
      ]) {
        final LinkReview review = LinkSecurityPolicy.review(url);
        expect(review.blocked, isFalse, reason: url);
        expect(review.risk, LinkRisk.medium, reason: url);
        expect(review.reasons, isNotEmpty, reason: url);
      }
    });

    test('危险或歧义链接被阻断', () {
      for (final String url in <String>[
        'javascript:alert(1)',
        'file:///C:/private.txt',
        'https://user:password@example.com',
        'http://127.0.0.1/admin',
        'http://[::1]/admin',
        'https://localhost/admin',
        'https://example.com:bad/path',
        'https://example.com/%0A',
        'https://example.com/%0B',
        'https://example.com/%1B',
        'https://example.com/%7F',
        'https://example.com/a b',
        'https://999.999.999.999/path',
        'http://2130706433/admin',
        'http://0x7f000001/admin',
        'http://127.1/admin',
        'http://0177.0.0.1/admin',
        'https://localhost./admin',
        'https://service.local./admin',
        'https://localtest.me/admin',
        'https://api.localtest.me/admin',
        'https://service.internal/admin',
        'https://db.lan/admin',
        'https://%6cocalhost/admin',
        'https://%31%32%37.0.0.1/admin',
        'https://example.com%2einternal/admin',
        'http://[fd00::1]/admin',
        r'https://example.com\@other.example/path',
        'https://ｌｏｃａｌｈｏｓｔ/admin',
        'https://bad_host.example/path',
        'https://example..com/path',
      ]) {
        final LinkReview review = LinkSecurityPolicy.review(url);
        expect(review.blocked, isTrue, reason: url);
        expect(review.risk, LinkRisk.high, reason: url);
        expect(review.reasons, isNotEmpty, reason: url);
      }
    });
  });

  testWidgets('正文链接可点击并去掉句末标点', (WidgetTester tester) async {
    String? tapped;
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: SelectableLinkText(
          '查看 https://example.com/path。',
          onLinkTap: (BuildContext context, String url) async {
            tapped = url;
          },
        ),
      ),
    ));

    await tester.tap(find.byType(SelectableText));
    await tester.pumpAndSettle();
    expect(tapped, 'https://example.com/path');
  });

  testWidgets('Markdown 写法中的裸网址也可点击', (WidgetTester tester) async {
    String? tapped;
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: SelectableLinkText(
          '[示例](https://example.com/wiki)',
          onLinkTap: (BuildContext context, String url) async {
            tapped = url;
          },
        ),
      ),
    ));

    await _tapLink(tester, 0);
    expect(tapped, 'https://example.com/wiki');
  });

  testWidgets('取消不打开链接并记录取消决定', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final List<Uri> launched = <Uri>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched.add(uri);
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    expect(find.text('打开链接前检查'), findsOneWidget);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();

    expect(launched, isEmpty);
    expect(audits, hasLength(1));
    expect(audits.single['actor'], 'user');
    expect(audits.single['decision'], 'cancelled');
    expect(audits.single['result'], 'not_opened');
    expect(audits.single.containsKey('proposal_id'), isFalse);
  });

  testWidgets('爱莉希雅发起的打开仍需确认并记录发起方', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final List<Uri> launched = <Uri>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched.add(uri);
      },
    );
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: Builder(
          builder: (BuildContext context) => TextButton(
            onPressed: () => coordinator.open(
              context,
              'https://example.com/path',
              source: '你发送的链接',
              actor: LinkActor.elysia,
            ),
            child: const Text('open'),
          ),
        ),
      ),
    ));

    await tester.tap(find.text('open'));
    await tester.pumpAndSettle();
    expect(find.text('爱莉希雅请求打开链接'), findsOneWidget);
    expect(find.text('爱莉希雅收到你发送的链接，想在确认后打开。'), findsOneWidget);
    expect(launched, isEmpty);
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();

    expect(launched, hasLength(1));
    expect(audits, hasLength(2));
    expect(audits.first['actor'], 'elysia');
    expect(audits.first['stage'], 'decision');
    expect(audits.first['result'], 'pending');
    expect(audits.last['stage'], 'result');
    expect(audits.last['proposal_id'], _issuedProposalId);
    expect(audits.last['proposal_token'], 'signed-proposal-token');
    expect(audits.first['request_id'], matches(RegExp(r'^lop_[0-9a-f]{32}$')));
  });

  testWidgets('确认按钮短时间内不可点击，防止瞬时穿透', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final List<Uri> launched = <Uri>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched.add(uri);
      },
    );
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: Builder(
          builder: (BuildContext context) => TextButton(
            onPressed: () =>
                coordinator.open(context, 'https://example.com/path'),
            child: const Text('open'),
          ),
        ),
      ),
    ));

    await tester.tap(find.text('open'));
    await tester.pump();
    final Finder confirm = find.widgetWithText(FilledButton, '仍要打开');
    expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
    await tester.pump(const Duration(milliseconds: 599));
    expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
    await tester.pump(const Duration(milliseconds: 1));
    expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();
    expect(launched, isEmpty);
    expect(audits, isEmpty);
    await tester.tap(find.text('我确认要打开这个链接'));
    await tester.pump();
    expect(tester.widget<FilledButton>(confirm).onPressed, isNotNull);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();
  });

  testWidgets('确认后只打开规范化链接并记录两个阶段', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final List<Uri> launched = <Uri>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched.add(uri);
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    final Finder dialog = find.byType(AlertDialog);
    expect(
      find.descendant(
        of: dialog,
        matching: find.textContaining('secret-token'),
      ),
      findsNothing,
    );
    expect(
      find.descendant(
        of: dialog,
        matching: find.textContaining('https://example.com/path?[查询参数已隐藏]'),
      ),
      findsOneWidget,
    );
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();

    expect(launched, hasLength(1));
    expect(launched.single.toString(),
        'https://example.com/path?token=secret-token');
    expect(audits, hasLength(2));
    expect(audits.first['stage'], 'decision');
    expect(audits.first['decision'], 'confirmed');
    expect(audits.first['result'], 'pending');
    expect(audits.first['request_id'], matches(RegExp(r'^lop_[0-9a-f]{32}$')));
    expect(audits.first.containsKey('proposal_id'), isFalse);
    expect(audits.first.containsKey('risk'), isFalse);
    expect(audits.first.containsKey('reasons'), isFalse);
    expect(audits.last, <String, dynamic>{
      'proposal_id': _issuedProposalId,
      'proposal_token': 'signed-proposal-token',
      'decision': 'confirmed',
      'result': 'opened',
      'stage': 'result',
    });
  });

  testWidgets('高风险链接不可绕过', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final List<Uri> launched = <Uri>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched.add(uri);
      },
    );
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: Builder(
          builder: (BuildContext context) => TextButton(
            onPressed: () =>
                coordinator.open(context, 'file:///C:/private.txt'),
            child: const Text('open'),
          ),
        ),
      ),
    ));

    await tester.tap(find.text('open'));
    await tester.pumpAndSettle();
    expect(find.text('链接已阻止'), findsOneWidget);
    expect(find.text('仍要打开'), findsNothing);
    await tester.tap(find.text('知道了'));
    await tester.pumpAndSettle();

    expect(launched, isEmpty);
    expect(audits.single['decision'], 'blocked');
    expect(audits.single['result'], 'not_opened');
  });

  testWidgets('打开前审计失败时不启动浏览器', (WidgetTester tester) async {
    final List<Uri> launched = <Uri>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        throw Exception('audit unavailable');
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched.add(uri);
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();

    expect(launched, isEmpty);
    expect(find.text('安全审查未写入审计，链接未打开'), findsOneWidget);
  });

  testWidgets('浏览器打开失败会记录失败结果', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        throw Exception('launch failed');
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();

    expect(audits.last['stage'], 'result');
    expect(audits.last['result'], 'failed');
    expect(audits.last['proposal_id'], _issuedProposalId);
    expect(audits.last['proposal_token'], 'signed-proposal-token');
    expect(find.text('链接打开失败，请检查系统浏览器设置'), findsOneWidget);
  });

  testWidgets('并发打开请求进入队列并返回实际受理结果', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final List<Uri> launched = <Uri>[];
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched.add(uri);
      },
    );
    late BuildContext hostContext;
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: Builder(
          builder: (BuildContext context) {
            hostContext = context;
            return const SizedBox.shrink();
          },
        ),
      ),
    ));

    final List<bool> accepted = await Future.wait(<Future<bool>>[
      coordinator.open(hostContext, 'https://first.example/path'),
      coordinator.open(hostContext, 'https://second.example/path'),
    ]);
    await tester.pumpAndSettle();
    expect(accepted, <bool>[true, true]);
    expect(find.byType(AlertDialog), findsOneWidget);
    expect(find.textContaining('https://first.example/path'), findsOneWidget);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();
    expect(find.textContaining('https://second.example/path'), findsOneWidget);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();

    expect(launched, isEmpty);
    expect(audits, hasLength(2));
    expect(audits.every((Map<String, dynamic> item) =>
        item['decision'] == 'cancelled'), isTrue);
  });

  testWidgets('队列满时返回未受理且关闭后拒绝新请求', (WidgetTester tester) async {
    late BuildContext hostContext;
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async =>
          <String, dynamic>{},
      launch: (Uri uri, [String? webWindowName]) async {
        fail('本测试不应打开链接');
      },
    );
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: Builder(
          builder: (BuildContext context) {
            hostContext = context;
            return const SizedBox.shrink();
          },
        ),
      ),
    ));

    final List<bool> accepted = await Future.wait(
      List<Future<bool>>.generate(LinkOpenCoordinator.maxQueuedRequests + 2,
          (int index) {
        return coordinator.open(
          hostContext,
          'https://example.com/$index',
        );
      }),
    );
    expect(accepted, <bool>[
      for (int index = 0; index < LinkOpenCoordinator.maxQueuedRequests + 1; index++)
        true,
      false,
    ]);
    await tester.pumpAndSettle();
    expect(find.byType(AlertDialog), findsOneWidget);
    for (int index = 0; index <= LinkOpenCoordinator.maxQueuedRequests; index++) {
      await tester.tap(find.text('取消'));
      await tester.pumpAndSettle();
    }
    await coordinator.close();
    expect(
      await coordinator.open(hostContext, 'https://example.com/after-close'),
      isFalse,
    );
  });

  testWidgets('Web 在用户手势内预留窗口且只记录未核实结果', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final List<String> events = <String>[];
    String? reservedWindow;
    String? launchedWindow;
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      isWeb: true,
      audit: (Map<String, dynamic> payload) async {
        events.add('audit:${payload['stage']}:${payload['result']}');
        audits.add(payload);
        return _issuedProposal(payload);
      },
      reserveWebWindow: (String windowName) async {
        events.add('reserve');
        reservedWindow = windowName;
        return true;
      },
      launch: (Uri uri, [String? webWindowName]) async {
        events.add('launch');
        launchedWindow = webWindowName;
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();

    expect(reservedWindow, startsWith('elysia-link-lop_'));
    expect(launchedWindow, reservedWindow);
    expect(events, <String>[
      'reserve',
      'audit:decision:pending',
      'launch',
      'audit:result:unverified',
    ]);
    expect(audits.last['result'], 'unverified');
    expect(audits.any((Map<String, dynamic> item) =>
        item['result'] == 'opened'), isFalse);
  });

  testWidgets('连点确认只触发一次预留窗口与审计', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    var reservations = 0;
    var launches = 0;
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      isWeb: true,
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      reserveWebWindow: (String windowName) async {
        reservations++;
        return true;
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launches++;
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    await _enableConfirmation(tester);
    for (var index = 0; index < 10; index++) {
      await tester.tap(find.text('仍要打开'), warnIfMissed: false);
    }
    await tester.pumpAndSettle();

    expect(reservations, 1);
    expect(launches, 1);
    expect(audits.where((item) => item['stage'] == 'decision'), hasLength(1));
    expect(audits.where((item) => item['stage'] == 'result'), hasLength(1));
  });

  testWidgets('审计失败时关闭预留的 Web 空窗口', (WidgetTester tester) async {
    final List<String> closedWindows = <String>[];
    String? reservedWindow;
    var launched = false;
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      isWeb: true,
      audit: (Map<String, dynamic> payload) async {
        throw Exception('audit unavailable');
      },
      reserveWebWindow: (String windowName) async {
        reservedWindow = windowName;
        return true;
      },
      closeWebWindow: (String windowName) async {
        closedWindows.add(windowName);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        launched = true;
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();

    expect(launched, isFalse);
    expect(closedWindows, <String>[reservedWindow!]);
  });

  testWidgets('Web 无法预留窗口时记录失败且不导航', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    bool launched = false;
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      isWeb: true,
      audit: (Map<String, dynamic> payload) async {
        audits.add(payload);
        return _issuedProposal(payload);
      },
      reserveWebWindow: (String windowName) async => false,
      launch: (Uri uri, [String? webWindowName]) async {
        launched = true;
      },
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pumpAndSettle();

    expect(launched, isFalse);
    expect(audits.last['result'], 'failed');
  });

  testWidgets('页面销毁后关闭会等待审计并补齐 unverified 结果', (WidgetTester tester) async {
    final List<Map<String, dynamic>> audits = <Map<String, dynamic>>[];
    final Completer<void> decisionStarted = Completer<void>();
    final Completer<void> finishDecision = Completer<void>();
    bool auditClosed = false;
    final LinkOpenCoordinator coordinator = LinkOpenCoordinator(
      audit: (Map<String, dynamic> payload) async {
        if (payload['stage'] == 'decision') {
          decisionStarted.complete();
          await finishDecision.future;
        }
        audits.add(payload);
        return _issuedProposal(payload);
      },
      launch: (Uri uri, [String? webWindowName]) async {
        fail('页面已销毁，不应再启动浏览器');
      },
      onClosed: () => auditClosed = true,
    );

    await tester.pumpWidget(_coordinatorHost(coordinator));
    await _tapLink(tester, 0);
    await _enableConfirmation(tester);
    await tester.tap(find.text('仍要打开'));
    await tester.pump();
    await decisionStarted.future;
    await tester.pumpWidget(const SizedBox.shrink());
    finishDecision.complete();
    await coordinator.close();
    await tester.pump();

    expect(auditClosed, isTrue);
    expect(audits, hasLength(2));
    expect(audits.first['result'], 'pending');
    expect(audits.last['result'], 'unverified');
    expect(audits.last['proposal_id'], _issuedProposalId);
    expect(audits.last['proposal_token'], 'signed-proposal-token');
  });
}

Widget _coordinatorHost(LinkOpenCoordinator coordinator) {
  return MaterialApp(
    home: Scaffold(
      body: SelectableLinkText(
        'https://example.com/path?token=secret-token',
        onLinkTap: (BuildContext context, String url) =>
            coordinator.open(context, url, source: '爱莉希雅回复'),
      ),
    ),
  );
}

Map<String, dynamic> _issuedProposal(Map<String, dynamic> payload) {
  if (payload['stage'] != 'decision') return <String, dynamic>{};
  return <String, dynamic>{
    'proposal_id': _issuedProposalId,
    'proposal_token': 'signed-proposal-token',
  };
}

Future<void> _enableConfirmation(WidgetTester tester) async {
  await tester.pump(const Duration(milliseconds: 600));
  await tester.tap(find.text('我确认要打开这个链接'));
  await tester.pumpAndSettle();
}

Future<void> _tapLink(WidgetTester tester, int index) async {
  final SelectableText selectable =
      tester.widget<SelectableText>(find.byType(SelectableText));
  final TextSpan root = selectable.textSpan!;
  final List<TextSpan> links = root.children!
      .whereType<TextSpan>()
      .where((TextSpan span) => span.recognizer != null)
      .toList();
  final TapGestureRecognizer recognizer =
      links[index].recognizer! as TapGestureRecognizer;
  recognizer.onTap!();
  await tester.pumpAndSettle();
}
