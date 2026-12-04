import 'dart:async';

import 'package:elysia_frontend/models/presentation_state.dart';
import 'package:elysia_frontend/presentation/live2d_texture.dart';
import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  const MethodChannel channel = MethodChannel('elysia/live2d');

  Widget buildTexture({String modelDir = 'assets/live2d/custom',
    String modelFile = 'model.model3.json'}) {
    return MaterialApp(
      home: Scaffold(
        body: Live2DTexture(
          modelDir: modelDir,
          modelFile: modelFile,
          presentation: PresentationState.idle,
        ),
      ),
    );
  }

  testWidgets('页面销毁后迟到加载结果会释放纹理', (tester) async {
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    final Completer<Map<dynamic, dynamic>> loadResult =
        Completer<Map<dynamic, dynamic>>();
    final List<MethodCall> calls = <MethodCall>[];
    messenger.setMockMethodCallHandler(channel, (call) async {
      calls.add(call);
      if (call.method == 'loadModel') {
        return loadResult.future;
      }
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));

    await tester.pumpWidget(buildTexture());
    await tester.pump();
    await tester.pumpWidget(const MaterialApp(home: SizedBox()));
    loadResult.complete(<String, dynamic>{'textureId': 42});
    await tester.pump();
    await tester.pump();

    final disposedIds = calls
        .where((call) => call.method == 'disposeModel')
        .map((call) => (call.arguments as Map)['textureId'])
        .toList();
    expect(disposedIds, contains(42));
  });

  testWidgets('模型路径变化会释放旧纹理并重新加载', (tester) async {
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    final List<MethodCall> calls = <MethodCall>[];
    var nextTextureId = 0;
    messenger.setMockMethodCallHandler(channel, (call) async {
      calls.add(call);
      if (call.method == 'loadModel') {
        nextTextureId++;
        return <String, dynamic>{'textureId': nextTextureId};
      }
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));

    await tester.pumpWidget(buildTexture());
    await tester.pumpAndSettle();
    expect(find.byType(Texture), findsOneWidget);

    await tester.pumpWidget(buildTexture(
      modelDir: 'assets/live2d/Other',
      modelFile: 'Other.model3.json',
    ));
    await tester.pumpAndSettle();

    final loadCalls = calls.where((call) => call.method == 'loadModel').toList();
    expect(loadCalls, hasLength(2));
    expect(
      (loadCalls.last.arguments as Map)['modelDir'],
      'assets/live2d/Other',
    );
    final disposedIds = calls
        .where((call) => call.method == 'disposeModel')
        .map((call) => (call.arguments as Map)['textureId'])
        .toList();
    expect(disposedIds, contains(1));
    expect(
      tester.widget<Texture>(find.byType(Texture)).textureId,
      2,
    );
  });
}
