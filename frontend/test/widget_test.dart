// 应用冒烟测试：验证主界面能正常构建。
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:elysia_frontend/config/app_config.dart';
import 'package:elysia_frontend/main.dart';
import 'package:elysia_frontend/screens/settings_screen.dart';

void main() {
  testWidgets('主界面能正常构建', (WidgetTester tester) async {
    await tester.pumpWidget(const ElysiaApp());
    expect(find.text('爱莉希雅'), findsOneWidget);
  });

  testWidgets('连接设置可保存 HTTPS / WSS', (WidgetTester tester) async {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    final AppConfig config = AppConfig.instance;
    config.update(useTls: false);
    await tester.pumpWidget(const MaterialApp(home: SettingsScreen()));
    await tester.tap(find.text('使用 HTTPS / WSS'));
    await tester.pump();
    await tester.scrollUntilVisible(
      find.text('保存'),
      300,
      scrollable: find.byType(Scrollable).first,
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('保存'));
    await tester.pump();
    expect(config.useTls, isTrue);
    config.update(useTls: false);
  });
}
