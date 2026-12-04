import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

import '../models/presentation_state.dart';

/// Live2D 原生纹理视图（阶段 L1 + L2 + L3）。
///
/// 通过 MethodChannel 请求原生层加载模型，拿到外部纹理 ID 后用
/// [Texture] 显示。加载失败时回调 [onUnavailable]，由上层回退静态立绘，
/// 不伪装 Live2D 能力。
///
/// L2：接收 [presentation]，在情绪/动作变化时调用原生 `setExpression` /
/// `setMotion` / `setParameter`，实现表情与动作控制。
///
/// L3：说话期间用过程式口型驱动 `ParamMouthOpenY`，使嘴型自然开合；
/// 停止说话时清除覆盖，交还模型自身控制。
class Live2DTexture extends StatefulWidget {
  const Live2DTexture({
    super.key,
    required this.modelDir,
    required this.modelFile,
    this.presentation,
    this.width = 768,
    this.height = 1024,
    this.modelScale = 1.8,
    this.onUnavailable,
  });

  /// Flutter asset 相对目录，如 `assets/live2d/custom`。
  final String modelDir;

  /// model3.json 文件名，如 `model.model3.json`。
  final String modelFile;

  /// 当前表现状态；非空时驱动表情/动作切换。
  final PresentationState? presentation;

  final int width;
  final int height;

  /// 模型在纹理中的渲染缩放：1.0 填满，>1 放大，<1 缩小。
  final double modelScale;

  /// 加载失败（无 SDK / 素材缺失 / 渲染初始化失败）时调用。
  final VoidCallback? onUnavailable;

  @override
  State<Live2DTexture> createState() => _Live2DTextureState();
}

class _Live2DTextureState extends State<Live2DTexture> {
  static const MethodChannel _channel = MethodChannel('elysia/live2d');

  /// PresentationAction → 动作组名（按模型适配；自备授权模型 仅有 Idle/TapBody）。
  static const Map<PresentationAction, String> _actionToMotionGroup =
      <PresentationAction, String>{
    PresentationAction.idle: 'Idle',
    PresentationAction.speaking: 'Idle',
    PresentationAction.thinking: 'Idle',
    PresentationAction.listening: 'Idle',
  };

  /// 口型同步更新周期：约 16 次/秒，足以呈现自然开合且不造成通道压力。
  static const Duration _lipSyncInterval = Duration(milliseconds: 60);

  int? _textureId;
  String? _error;
  bool _destroyed = false;
  int _loadGeneration = 0;

  // 记录上一次下发的情绪/动作，避免重复调用原生。
  String? _lastEmotion;
  PresentationAction? _lastAction;

  // L3：过程式口型同步状态。
  Timer? _lipSyncTimer;
  double _lipPhase = 0.0;
  final math.Random _lipRandom = math.Random();

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  Future<void> _load() async {
    final int generation = ++_loadGeneration;
    try {
      final Map<dynamic, dynamic>? result =
          await _channel.invokeMethod<Map<dynamic, dynamic>>(
        'loadModel',
        <String, dynamic>{
          'modelDir': widget.modelDir,
          'modelFile': widget.modelFile,
          'width': widget.width,
          'height': widget.height,
          'modelScale': widget.modelScale,
        },
      );
      final Object? id = result?['textureId'];
      if (!mounted || _destroyed || generation != _loadGeneration) {
        if (id is int) _disposeTexture(id);
        return;
      }
      if (id is int) {
        setState(() => _textureId = id);
        _applyPresentation();
      } else {
        _fail('原生层未返回纹理 ID');
      }
    } on PlatformException catch (e) {
      if (!mounted || _destroyed || generation != _loadGeneration) return;
      _fail(e.message ?? 'Live2D 加载失败');
    } on MissingPluginException {
      if (!mounted || _destroyed || generation != _loadGeneration) return;
      _fail('当前平台未编译 Live2D 原生插件');
    }
  }

  void _disposeTexture(int textureId) {
    unawaited(
      _channel.invokeMethod<void>(
        'disposeModel',
        <String, dynamic>{'textureId': textureId},
      ).catchError((Object _) {}),
    );
  }

  void _releaseTexture() {
    final int? id = _textureId;
    _textureId = null;
    if (id != null) _disposeTexture(id);
  }

  void _fail(String message) {
    if (!mounted) return;
    setState(() => _error = message);
    widget.onUnavailable?.call();
  }

  /// 将当前 [PresentationState] 映射为原生表情/动作/参数调用。
  void _applyPresentation() {
    final int? id = _textureId;
    final PresentationState? presentation = widget.presentation;
    if (id == null || presentation == null) return;

    final String emotionKey = presentation.emotion.key;
    if (_lastEmotion != emotionKey) {
      _lastEmotion = emotionKey;
      unawaited(_channel.invokeMethod<void>(
        'setExpression',
        <String, dynamic>{'textureId': id, 'expression': emotionKey},
      ).catchError((Object _) {}));
    }

    final PresentationAction action = presentation.action;
    if (_lastAction != action) {
      _lastAction = action;
      final String group = _actionToMotionGroup[action] ?? 'Idle';
      unawaited(_channel.invokeMethod<void>(
        'setMotion',
        <String, dynamic>{'textureId': id, 'group': group, 'index': -1},
      ).catchError((Object _) {}));

      // 说话时启动过程式口型同步；停止时清除覆盖。
      if (action == PresentationAction.speaking) {
        _startLipSync();
      } else {
        _stopLipSync();
      }
    }
  }

  /// 启动过程式口型同步：用多频率正弦叠加模拟自然说话嘴型。
  ///
  /// 不依赖音频振幅（当前 SAPI TTS 不向 Dart 暴露音频流），
  /// 通过音节开合 + 慢速语调包络 + 随机抖动生成可信的嘴型曲线。
  void _startLipSync() {
    _lipSyncTimer?.cancel();
    _lipPhase = 0.0;
    _lipSyncTimer = Timer.periodic(_lipSyncInterval, (Timer t) {
      final int? currentId = _textureId;
      if (!mounted || currentId == null) {
        t.cancel();
        return;
      }
      // 基频约 5.8 Hz（60ms 步进 0.55 rad ≈ 9.16 rad/s ÷ 2π）。
      _lipPhase += 0.55;
      // 音节开合：sin² 使嘴型在闭→开→闭之间平滑过渡。
      final double syllable = math.sin(_lipPhase);
      final double openCurve = syllable * syllable;
      // 慢速语调包络（约 1.3 Hz），让部分音节开口更大，模拟语调节奏。
      final double phrasing = 0.4 + 0.6 * (0.5 + 0.5 * math.sin(_lipPhase * 0.22));
      // 微小随机抖动，避免机械感。
      final double jitter = 0.85 + 0.3 * _lipRandom.nextDouble();
      final double value =
          (0.15 + 0.6 * openCurve * phrasing) * jitter;
      unawaited(_channel.invokeMethod<void>(
        'setParameter',
        <String, dynamic>{
          'textureId': currentId,
          'id': 'ParamMouthOpenY',
          'value': value.clamp(0.0, 1.0),
        },
      ).catchError((Object _) {}));
    });
  }

  /// 停止口型同步，清除嘴型参数覆盖，交还模型自身控制。
  void _stopLipSync() {
    _lipSyncTimer?.cancel();
    _lipSyncTimer = null;
    final int? id = _textureId;
    if (id != null) {
      unawaited(_channel.invokeMethod<void>(
        'clearParameter',
        <String, dynamic>{'textureId': id, 'id': 'ParamMouthOpenY'},
      ).catchError((Object _) {}));
    }
  }

  @override
  void didUpdateWidget(Live2DTexture oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.modelDir != widget.modelDir ||
        oldWidget.modelFile != widget.modelFile) {
      _loadGeneration++;
      _stopLipSync();
      _releaseTexture();
      _error = null;
      _lastEmotion = null;
      _lastAction = null;
      unawaited(_load());
      return;
    }
    // 情绪/动作变化时驱动原生；无需重建纹理。
    if (oldWidget.presentation?.emotion.key !=
            widget.presentation?.emotion.key ||
        oldWidget.presentation?.action != widget.presentation?.action) {
      _applyPresentation();
    }
  }

  @override
  void dispose() {
    _destroyed = true;
    _loadGeneration++;
    _stopLipSync();
    _releaseTexture();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final int? id = _textureId;
    if (id != null) {
      return Texture(textureId: id);
    }
    return Center(
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: <Widget>[
          if (_error == null)
            SizedBox(
              width: 22,
              height: 22,
              child: CircularProgressIndicator(
                strokeWidth: 2,
                color: Colors.white.withValues(alpha: 0.4),
              ),
            )
          else
            Icon(
              Icons.error_outline,
              size: 28,
              color: Colors.white.withValues(alpha: 0.35),
            ),
          const SizedBox(height: 10),
          Text(
            _error ?? 'Live2D 模型加载中…',
            textAlign: TextAlign.center,
            style: TextStyle(
              fontSize: 11,
              height: 1.5,
              color: Colors.white.withValues(alpha: 0.45),
            ),
          ),
        ],
      ),
    );
  }
}
