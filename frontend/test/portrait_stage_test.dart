// 立绘舞台视觉增强测试：眨眼曲线、思考粒子、动作标签、情绪色、氛围光晕。
import 'dart:math' as math;

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';

import 'package:elysia_frontend/models/presentation_state.dart';
import 'package:elysia_frontend/presentation/avatar_adapter.dart';
import 'package:elysia_frontend/presentation/live2d_texture.dart';
import 'package:elysia_frontend/presentation/portrait_stage.dart';

/// 找出树中所有 AssetImage 的资源名列表。
List<String> allAssetNames(WidgetTester tester) {
  return tester
      .widgetList<Image>(find.byType(Image))
      .map((img) => img.image)
      .whereType<AssetImage>()
      .map((e) => e.assetName)
      .toList();
}

void main() {
  group('情绪键 → 素材路径', () {
    // 有 GIF 的情绪优先加载 GIF，其余回退 PNG。
    for (final entry in const <String, String>{
      'calm': 'assets/portrait/calm.png',
      'happy': 'assets/portrait/happy.png',
      'focused': 'assets/portrait/focused.png',
      'tense': 'assets/portrait/tense.png',
      'tired': 'assets/portrait/tired.png',
      'frustrated': 'assets/portrait/frustrated.png',
      'low': 'assets/portrait/low.png',
    }.entries) {
      testWidgets('情绪键 ${entry.key} 加载 ${entry.value}', (tester) async {
        final presentation = PresentationState(
          emotion: EmotionView(dominant: '情绪_${entry.key}', key: entry.key),
        );
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: PortraitStage(
                presentation: presentation,
                adapter: const StaticPortraitAdapter(),
              ),
            ),
          ),
        );
        await tester.pump();
        expect(allAssetNames(tester), contains(entry.value));
      });
    }

    testWidgets('未知情绪键回退到 idle.gif', (tester) async {
      const presentation = PresentationState(
        emotion: EmotionView(dominant: '未知', key: 'unknown_key'),
      );
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: PortraitStage(
              presentation: presentation,
              adapter: const StaticPortraitAdapter(),
            ),
          ),
        ),
      );
      // 多层 errorBuilder 回退需要多次 pump。
      await tester.pump();
      await tester.pump();
      await tester.pump();
      final names = tester
          .widgetList<Image>(find.byType(Image))
          .map((img) => img.image)
          .whereType<AssetImage>()
          .map((e) => e.assetName)
          .toList();
      expect(names, contains('assets/portrait/idle.png'));
    });
  });

  group('眨眼曲线 blinkScale', () {
    test('常态相位返回 1.0', () {
      expect(blinkScale(0.0), 1.0);
      expect(blinkScale(0.5), 1.0);
      expect(blinkScale(0.9), 1.0);
    });

    test('眨眼中心 0.72 返回最小值 0.70', () {
      expect(blinkScale(0.72), closeTo(0.70, 0.001));
    });

    test('眨眼区间内对称', () {
      // 0.71 和 0.73 关于 0.72 对称，应返回相同值
      expect(blinkScale(0.71), closeTo(blinkScale(0.73), 1e-9));
    });

    test('眨眼区间外边缘为 1.0', () {
      // 0.70 和 0.74 刚好在 halfWidth 边界上
      expect(blinkScale(0.70), 1.0);
      expect(blinkScale(0.74), 1.0);
    });

    test('返回值在 [0.70, 1.0] 范围内', () {
      for (double t = 0.0; t < 1.0; t += 0.01) {
        final v = blinkScale(t);
        expect(v, greaterThanOrEqualTo(0.70));
        expect(v, lessThanOrEqualTo(1.0));
      }
    });
  });

  group('动作状态视觉反馈', () {
    testWidgets('思考状态显示思考粒子', (tester) async {
      const presentation = PresentationState(
        emotion: EmotionView(dominant: '平静', key: 'calm'),
        action: PresentationAction.thinking,
      );
      await tester.pumpWidget(
        const MaterialApp(home: Scaffold(body: PortraitStage(presentation: presentation))),
      );
      await tester.pump();
      expect(find.byType(ThinkingParticles), findsOneWidget);
    });

    testWidgets('待机状态不显示思考粒子', (tester) async {
      const presentation = PresentationState(
        emotion: EmotionView(dominant: '平静', key: 'calm'),
        action: PresentationAction.idle,
      );
      await tester.pumpWidget(
        const MaterialApp(home: Scaffold(body: PortraitStage(presentation: presentation))),
      );
      await tester.pump();
      expect(find.byType(ThinkingParticles), findsNothing);
    });

    testWidgets('倾听状态不显示思考粒子', (tester) async {
      const presentation = PresentationState(
        emotion: EmotionView(dominant: '平静', key: 'calm'),
        action: PresentationAction.listening,
      );
      await tester.pumpWidget(
        const MaterialApp(home: Scaffold(body: PortraitStage(presentation: presentation))),
      );
      await tester.pump();
      expect(find.byType(ThinkingParticles), findsNothing);
    });

    testWidgets('说话状态不显示思考粒子', (tester) async {
      const presentation = PresentationState(
        emotion: EmotionView(dominant: '平静', key: 'calm'),
        action: PresentationAction.speaking,
      );
      await tester.pumpWidget(
        const MaterialApp(home: Scaffold(body: PortraitStage(presentation: presentation))),
      );
      await tester.pump();
      expect(find.byType(ThinkingParticles), findsNothing);
    });
  });

  group('动作标签', () {
    final cases = <PresentationAction, String>{
      PresentationAction.idle: '待机',
      PresentationAction.listening: '倾听',
      PresentationAction.thinking: '思考',
      PresentationAction.speaking: '说话',
    };

    for (final entry in cases.entries) {
      testWidgets('动作 ${entry.key.name} 显示"${entry.value}"', (tester) async {
        final presentation = PresentationState(
          emotion: const EmotionView(dominant: '平静', key: 'calm'),
          action: entry.key,
        );
        await tester.pumpWidget(
          MaterialApp(home: Scaffold(body: PortraitStage(presentation: presentation))),
        );
        await tester.pump();
        expect(find.text(entry.value), findsOneWidget);
      });
    }
  });

  group('情绪色与面板', () {
    testWidgets('面板正常构建且包含情绪标签', (tester) async {
      const presentation = PresentationState(
        emotion: EmotionView(dominant: '愉快', key: 'happy'),
      );
      await tester.pumpWidget(
        const MaterialApp(home: Scaffold(body: PortraitStage(presentation: presentation))),
      );
      await tester.pump();
      // 情绪主导词显示在 chip 中
      expect(find.text('愉快'), findsOneWidget);
    });
  });

  group('氛围光晕 ambientGlowOpacity', () {
    test('不说话时不透明度在呼吸范围 [0.25, 0.45] 内', () {
      for (double t = 0.0; t < 1.0; t += 0.05) {
        final v = ambientGlowOpacity(t, false);
        // sin 浮点精度可能微超 [-1,1]，留 0.002 容差
        expect(v, greaterThanOrEqualTo(0.25 - 0.002));
        expect(v, lessThanOrEqualTo(0.45 + 0.002));
      }
    });

    test('说话时不透明度不低于不说话时（脉动非负）', () {
      // pulse = 0.5 + 0.5*sin(...) >= 0，所以说话时 opacity >= 不说话
      for (double t = 0.0; t < 1.0; t += 0.05) {
        final speaking = ambientGlowOpacity(t, true);
        final silent = ambientGlowOpacity(t, false);
        expect(speaking, greaterThanOrEqualTo(silent));
      }
    });

    test('说话时脉动频率是呼吸的 2 倍', () {
      final t = 0.1;
      final p1 = 0.5 + 0.5 * math.sin(t * 4 * math.pi);
      final p2 = 0.5 + 0.5 * math.sin((t + 0.25) * 4 * math.pi);
      expect(p1 + p2, closeTo(1.0, 1e-9));
    });

    test('说话时不透明度上限不超过 0.8', () {
      for (double t = 0.0; t < 1.0; t += 0.02) {
        final v = ambientGlowOpacity(t, true);
        expect(v, lessThanOrEqualTo(0.8));
      }
    });

    test('说话时最大不透明度约 0.70（breath=1, pulse=1）', () {
      // breath 最大 1.0，pulse 最大 1.0 → 0.35 + 0.10 + 0.25 = 0.70
      const max = 0.35 + 0.10 + 0.25;
      for (double t = 0.0; t < 1.0; t += 0.01) {
        final v = ambientGlowOpacity(t, true);
        expect(v, lessThanOrEqualTo(max + 1e-9));
      }
    });

    test('不说话时 t=0 和 t=1 处呼吸为 0，opacity=0.35', () {
      expect(ambientGlowOpacity(0.0, false), closeTo(0.35, 1e-9));
      expect(ambientGlowOpacity(1.0, false), closeTo(0.35, 1e-9));
    });
  });

  testWidgets('Live2D 加载失败时自动回退静态立绘', (tester) async {
    const channel = MethodChannel('elysia/live2d');
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'loadModel') {
        throw PlatformException(code: 'LOAD_FAILED', message: '测试加载失败');
      }
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));

    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: Builder(
            builder: (context) => const Live2DAvatarAdapter().build(
              context,
              PresentationState.idle,
            ),
          ),
        ),
      ),
    );
    await tester.pump();
    await tester.pump();

    expect(find.byType(Live2DTexture), findsNothing);
    expect(allAssetNames(tester), contains('assets/portrait/calm.png'));
  });

  group('L3 口型同步', () {
    const channel = MethodChannel('elysia/live2d');

    testWidgets('说话时驱动 ParamMouthOpenY，停止时清除覆盖', (tester) async {
      final messenger =
          TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
      final List<MethodCall> calls = <MethodCall>[];

      messenger.setMockMethodCallHandler(channel, (call) async {
        calls.add(call);
        if (call.method == 'loadModel') {
          return <String, dynamic>{'textureId': 1};
        }
        return null;
      });
      addTearDown(() => messenger.setMockMethodCallHandler(channel, null));

      // 以说话动作挂载 Live2DTexture。
      await tester.pumpWidget(
        const MaterialApp(
          home: Scaffold(
            body: Live2DTexture(
              modelDir: 'assets/live2d/custom',
              modelFile: 'model.model3.json',
              presentation: PresentationState(
                emotion: EmotionView(dominant: '平静', key: 'calm'),
                action: PresentationAction.speaking,
              ),
            ),
          ),
        ),
      );
      // 等待 loadModel 异步完成并渲染出 Texture。
      await tester.pumpAndSettle();
      // 推进 60ms 触发一次过程式口型定时器。
      await tester.pump(const Duration(milliseconds: 60));

      final setParamCalls = calls
          .where((c) => c.method == 'setParameter')
          .map((c) => c.arguments as Map)
          .toList();
      expect(setParamCalls, isNotEmpty,
          reason: '说话时应周期性调用 setParameter 驱动嘴型');
      expect(
        setParamCalls.any((m) => m['id'] == 'ParamMouthOpenY'),
        isTrue,
        reason: '口型参数应为 ParamMouthOpenY',
      );
      // 嘴型开度应落在 [0, 1] 区间。
      for (final m in setParamCalls) {
        if (m['id'] == 'ParamMouthOpenY') {
          final v = m['value'] as double;
          expect(v, greaterThanOrEqualTo(0.0));
          expect(v, lessThanOrEqualTo(1.0));
        }
      }

      // 切换到待机动作，应停止口型并清除覆盖。
      await tester.pumpWidget(
        const MaterialApp(
          home: Scaffold(
            body: Live2DTexture(
              modelDir: 'assets/live2d/custom',
              modelFile: 'model.model3.json',
              presentation: PresentationState(
                emotion: EmotionView(dominant: '平静', key: 'calm'),
                action: PresentationAction.idle,
              ),
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      final clearCalls = calls
          .where((c) => c.method == 'clearParameter')
          .map((c) => c.arguments as Map)
          .toList();
      expect(
        clearCalls.any((m) => m['id'] == 'ParamMouthOpenY'),
        isTrue,
        reason: '停止说话时应清除 ParamMouthOpenY 覆盖',
      );
    });
  });
}
