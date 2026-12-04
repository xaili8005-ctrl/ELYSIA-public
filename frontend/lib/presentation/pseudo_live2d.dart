import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../models/presentation_state.dart';

/// 伪 Live2D 立绘（方案 B 替代）。
///
/// 用程序化动画模拟 Live2D 的呼吸、身体微摆与说话律动，
/// 不依赖原生插件与模型文件，素材为单张透明底全身立绘。
///
/// 局限：无眨眼、无口型同步（需要分层素材 + Cubism Editor 才能实现）。
class PseudoLive2D extends StatefulWidget {
  const PseudoLive2D({
    super.key,
    required this.assetPath,
    required this.presentation,
  });

  final String assetPath;
  final PresentationState presentation;

  @override
  State<PseudoLive2D> createState() => _PseudoLive2DState();
}

class _PseudoLive2DState extends State<PseudoLive2D>
    with SingleTickerProviderStateMixin {
  late final AnimationController _ctrl;
  late bool _speaking;

  @override
  void initState() {
    super.initState();
    _speaking = widget.presentation.action == PresentationAction.speaking;
    // 60 FPS，由 Ticker 驱动；动画值在 build 时根据 elapsed 计算。
    _ctrl = AnimationController(
      vsync: this,
      duration: const Duration(seconds: 1),
    )..repeat();
  }

  @override
  void didUpdateWidget(PseudoLive2D oldWidget) {
    super.didUpdateWidget(oldWidget);
    _speaking = widget.presentation.action == PresentationAction.speaking;
  }

  @override
  void dispose() {
    _ctrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AnimatedBuilder(
      animation: _ctrl,
      builder: (BuildContext context, Widget? child) {
        // elapsed 以秒为单位，用于连续计算正弦动画
        final double t =
            (_ctrl.lastElapsedDuration?.inMilliseconds ?? 0) / 1000.0;

        // 呼吸：~0.22Hz，纵向轻微缩放 + 上移
        final double breath = math.sin(2 * math.pi * 0.22 * t);
        final double scaleY = 1.0 + breath * 0.012;
        final double translateY = -breath * 2.5;

        // 身体微摆：~0.12Hz，小幅旋转 + 横移
        final double sway = math.sin(2 * math.pi * 0.12 * t + 0.7);
        final double rotation = sway * 0.006; // ~0.34°
        final double translateX = sway * 1.5;

        // 说话律动：~4Hz 的上下脉冲 + 轻微缩放
        double speakY = 0.0;
        double speakScale = 1.0;
        if (_speaking) {
          final double sp = math.sin(2 * math.pi * 4.0 * t);
          speakY = -sp.abs() * 2.2;
          speakScale = 1.0 + sp.abs() * 0.006;
        }

        return Transform.translate(
          offset: Offset(translateX, translateY + speakY),
          child: Transform.rotate(
            angle: rotation,
            alignment: Alignment.bottomCenter,
            child: Transform.scale(
              scaleY: scaleY * speakScale,
              alignment: Alignment.bottomCenter,
              child: child,
            ),
          ),
        );
      },
      child: Image.asset(
        widget.assetPath,
        fit: BoxFit.contain,
      ),
    );
  }
}
