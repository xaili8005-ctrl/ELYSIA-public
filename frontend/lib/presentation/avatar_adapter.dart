import 'package:flutter/foundation.dart'
    show defaultTargetPlatform, kIsWeb, TargetPlatform;
import 'package:material_ui/material_ui.dart';

import '../config/app_config.dart';
import '../models/presentation_state.dart';
import 'live2d_texture.dart';
import 'local_portrait.dart';
import 'pseudo_live2d.dart';

/// 形象适配器（手册 10.2 / 10.3）。
///
/// 静态立绘与未来的 Live2D 共用同一接口：素材与许可就绪后替换实现即可，
/// 界面层不感知具体表现技术。
abstract class AvatarAdapter {
  const AvatarAdapter();

  /// 实现标识，便于排查当前使用的表现方式。
  String get kind;

  /// 是否可用；素材/许可缺失时为 false，界面如实提示原因。
  bool get available;

  /// 未启用原因，直接展示，不伪装能力。
  String get unavailableReason;

  Widget build(BuildContext context, PresentationState presentation);
}

/// 当前默认适配器：
/// - Windows 且开启 Live2D → Hiyori Live2D
/// - 其余（含 Live2D 关闭）→ 爱莉希雅伪 Live2D（呼吸/摆动/说话律动）
AvatarAdapter defaultAvatarAdapter() {
  if (!kIsWeb && defaultTargetPlatform == TargetPlatform.windows) {
    if (AppConfig.instance.useLive2D) {
      return const Live2DAvatarAdapter();
    }
  }
  return const PseudoLive2DAdapter();
}

/// 静态立绘（手册 10.2）：只按后端状态切换素材，不编造素材不支持的动作。
class StaticPortraitAdapter extends AvatarAdapter {
  const StaticPortraitAdapter();

  static const String basePath = 'assets/portrait';

  @override
  String get kind => 'static';

  @override
  bool get available => true;

  @override
  String get unavailableReason => '';

  @override
  Widget build(BuildContext context, PresentationState presentation) {
    // 优先使用设置页指定的本地图片（无需重新打包），其次内置素材
    final Widget? local = localPortrait(AppConfig.instance.portraitPath);
    if (local != null) {
      return local;
    }
    return _PortraitImage(emotionKey: presentation.emotion.key);
  }
}

/// Live2D 适配器（手册 10.3，方案 B 原生桥接，阶段 L1）。
///
/// 模型路径来自 [AppConfig]，可在设置页配置；默认使用官方示例 Hiyori。
/// 原生插件或素材缺失时由 [_Live2DStage] 自动回退静态立绘。
class Live2DAvatarAdapter extends AvatarAdapter {
  const Live2DAvatarAdapter();

  @override
  String get kind => 'live2d';

  @override
  bool get available => true;

  @override
  String get unavailableReason => '';

  @override
  Widget build(BuildContext context, PresentationState presentation) =>
      _Live2DStage(presentation: presentation);
}

/// 伪 Live2D 适配器：用单张透明底立绘做程序化呼吸/摆动/说话律动。
class PseudoLive2DAdapter extends AvatarAdapter {
  const PseudoLive2DAdapter();

  static const String bodyAsset = 'assets/portrait/elysia_body.png';

  @override
  String get kind => 'pseudo_live2d';

  @override
  bool get available => true;

  @override
  String get unavailableReason => '';

  @override
  Widget build(BuildContext context, PresentationState presentation) {
    return PseudoLive2D(
      assetPath: bodyAsset,
      presentation: presentation,
    );
  }
}

/// Live2D 舞台：持有回退状态，加载失败时降级为静态立绘。
class _Live2DStage extends StatefulWidget {
  const _Live2DStage({required this.presentation});

  final PresentationState presentation;

  @override
  State<_Live2DStage> createState() => _Live2DStageState();
}

class _Live2DStageState extends State<_Live2DStage> {
  bool _unavailable = false;

  @override
  Widget build(BuildContext context) {
    if (_unavailable) {
      return const StaticPortraitAdapter().build(context, widget.presentation);
    }
    return Live2DTexture(
      modelDir: AppConfig.instance.live2dModelDir,
      modelFile: AppConfig.instance.live2dModelFile,
      presentation: widget.presentation,
      onUnavailable: () {
        if (mounted) setState(() => _unavailable = true);
      },
    );
  }
}

class _PortraitImage extends StatelessWidget {
  const _PortraitImage({required this.emotionKey});

  final String emotionKey;

  @override
  Widget build(BuildContext context) {
    // 优先 GIF（带动画），回退 PNG，再回退 idle，最后占位提示。
    return Image.asset(
      '${StaticPortraitAdapter.basePath}/$emotionKey.gif',
      fit: BoxFit.contain,
      errorBuilder: (BuildContext context, Object error, StackTrace? stack) =>
          Image.asset(
        '${StaticPortraitAdapter.basePath}/$emotionKey.png',
        fit: BoxFit.contain,
        errorBuilder: (BuildContext context, Object error, StackTrace? stack) =>
            Image.asset(
          '${StaticPortraitAdapter.basePath}/idle.gif',
          fit: BoxFit.contain,
          errorBuilder: (BuildContext context, Object error,
                  StackTrace? stack) =>
              Image.asset(
            '${StaticPortraitAdapter.basePath}/idle.png',
            fit: BoxFit.contain,
            errorBuilder: (BuildContext context, Object error,
                    StackTrace? stack) =>
                const _PortraitPlaceholder(),
          ),
        ),
      ),
    );
  }
}

class _PortraitPlaceholder extends StatelessWidget {
  const _PortraitPlaceholder();

  @override
  Widget build(BuildContext context) {
    return Center(
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: <Widget>[
          Icon(
            Icons.image_outlined,
            size: 40,
            color: Colors.white.withValues(alpha: 0.25),
          ),
          const SizedBox(height: 10),
          Text(
            '立绘素材未就绪',
            style: TextStyle(
              fontSize: 12.5,
              color: Colors.white.withValues(alpha: 0.55),
            ),
          ),
          const SizedBox(height: 4),
          Text(
            '放入 assets/portrait/idle.png，\n或在「连接设置」填写本地图片路径',
            textAlign: TextAlign.center,
            style: TextStyle(
              fontSize: 11,
              height: 1.5,
              color: Colors.white.withValues(alpha: 0.35),
            ),
          ),
        ],
      ),
    );
  }
}
