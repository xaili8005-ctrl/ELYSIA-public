import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../models/presentation_state.dart';
import 'avatar_adapter.dart';

/// 立绘舞台（手册 10.2 / 10.5）。
///
/// 只呈现后端下发的表现状态；素材与语音未就绪时如实提示，
/// 不制造素材不支持的动作。
///
/// 视觉层（总提示词 §5-7 要求）：
/// - 情绪立绘切换 cross-fade 平滑过渡
/// - 面板情绪色随情绪键 AnimatedContainer 渐变
/// - 角色身后情绪色氛围光晕，说话时脉动
/// - 待机呼吸浮动 + 周期性眨眼 + 眼神微动（让静态立绘有"活着"的感觉）
/// - 动作联动头部运动：思考偏头、说话轻点头、倾听微前倾
/// - 思考时浮动粒子反馈
class PortraitStage extends StatefulWidget {
  const PortraitStage({
    required this.presentation,
    this.action,
    this.adapter,
    super.key,
  });

  final PresentationState presentation;

  /// 本地交互覆盖（思考中/说话中）；为空时使用后端下发的动作。
  final PresentationAction? action;

  /// 表现实现；默认静态立绘，Live2D 接入后从这里替换。
  final AvatarAdapter? adapter;

  @override
  State<PortraitStage> createState() => _PortraitStageState();
}

class _PortraitStageState extends State<PortraitStage>
    with SingleTickerProviderStateMixin {
  static const Color _panelColor = Color(0xFF17141D);

  /// 情绪键 → 氛围色（单一真源，所有视觉元素消费此映射）。
  static const Map<String, Color> _accents = <String, Color>{
    'calm': Color(0xFFB39DDB),
    'happy': Color(0xFFFFD54F),
    'focused': Color(0xFF80DEEA),
    'tired': Color(0xFF9E9E9E),
    'tense': Color(0xFFFF8A65),
    'frustrated': Color(0xFFE57373),
    'low': Color(0xFF7986CB),
  };

  late final AnimationController _idle;

  @override
  void initState() {
    super.initState();
    // 3 秒一个周期：包含呼吸、眨眼、眼神微动三个相位，节奏更明显。
    _idle = AnimationController(
      vsync: this,
      duration: const Duration(seconds: 3),
    )..repeat();
  }

  @override
  void dispose() {
    _idle.dispose();
    super.dispose();
  }

  Color get _accent =>
      _accents[widget.presentation.emotion.key] ?? _accents['calm']!;

  PresentationAction get _resolved =>
      widget.action ?? widget.presentation.action;

  @override
  Widget build(BuildContext context) {
    final Color accent = _accent;
    final AvatarAdapter avatar = widget.adapter ?? defaultAvatarAdapter();
    final PresentationAction action = _resolved;

    return AnimatedContainer(
      duration: const Duration(milliseconds: 600),
      curve: Curves.easeOut,
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(18),
        border: Border.all(color: accent.withValues(alpha: 0.30)),
        gradient: LinearGradient(
          begin: Alignment.topCenter,
          end: Alignment.bottomCenter,
          colors: <Color>[accent.withValues(alpha: 0.18), _panelColor],
        ),
      ),
      padding: const EdgeInsets.all(16),
      child: Column(
        children: <Widget>[
          Expanded(
            child: Center(
              child: _PortraitArea(
                avatar: avatar,
                presentation: widget.presentation,
                accent: accent,
                idle: _idle,
                action: action,
              ),
            ),
          ),
          const SizedBox(height: 12),
          AnimatedSwitcher(
            duration: const Duration(milliseconds: 300),
            child: Wrap(
              key: ValueKey<String>('${action.name}-${widget.presentation.emotion.key}'),
              spacing: 8,
              runSpacing: 8,
              alignment: WrapAlignment.center,
              children: <Widget>[
                _chip(_actionLabel(action), accent),
                _chip(
                  widget.presentation.emotion.dominant,
                  accent.withValues(alpha: 0.65),
                ),
                if (!avatar.available)
                  _chip(avatar.unavailableReason, const Color(0xFF9E9E9E)),
              ],
            ),
          ),
        ],
      ),
    );
  }

  String _actionLabel(PresentationAction value) => switch (value) {
        PresentationAction.listening => '倾听',
        PresentationAction.thinking => '思考',
        PresentationAction.speaking => '说话',
        PresentationAction.idle => '待机',
      };

  Widget _chip(String text, Color color) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
      decoration: BoxDecoration(
        color: color.withValues(alpha: 0.14),
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: color.withValues(alpha: 0.35)),
      ),
      child: Text(
        text,
        style: TextStyle(fontSize: 11.5, color: color),
      ),
    );
  }
}

/// 立绘显示区：氛围光晕 + 呼吸 + 眨眼 + 眼神微动 + 动作联动 + cross-fade。
class _PortraitArea extends StatelessWidget {
  const _PortraitArea({
    required this.avatar,
    required this.presentation,
    required this.accent,
    required this.idle,
    required this.action,
  });

  final AvatarAdapter avatar;
  final PresentationState presentation;
  final Color accent;
  final Animation<double> idle;
  final PresentationAction action;

  @override
  Widget build(BuildContext context) {
    final bool thinking = action == PresentationAction.thinking;
    final bool speaking = action == PresentationAction.speaking;
    final bool listening = action == PresentationAction.listening;

    return LayoutBuilder(
      builder: (BuildContext context, BoxConstraints constraints) {
        final double size = math.min(constraints.maxWidth, constraints.maxHeight);
        return SizedBox(
          width: size,
          height: size,
          child: Stack(
            alignment: Alignment.center,
            children: <Widget>[
              // 情绪氛围光晕（视觉主导层）
              _AmbientGlow(accent: accent, idle: idle, speaking: speaking),
              // 思考粒子（仅思考时显示）
              if (thinking)
                Positioned.fill(
                  child: ThinkingParticles(accent: accent, idle: idle),
                ),
              // 立绘本体：呼吸 + 眨眼 + 眼神微动 + 动作联动
              AnimatedBuilder(
                animation: idle,
                builder: (BuildContext context, Widget? child) {
                  if (avatar.kind != 'static') {
                    return child ?? const SizedBox.shrink();
                  }
                  final double t = idle.value;
                  final double phase = t * 2 * math.pi;

                  // 呼吸：3% 缩放 + 5px 上下浮动（明显可感）
                  final double breathScale = 1.0 + 0.03 * math.sin(phase);
                  final double breathDy = 5.0 * math.sin(phase);

                  // 眨眼：垂直方向短暂压缩（blinkScale 控制）
                  final double blinkY = blinkScale(t);

                  // 眼神微动：缓慢漂移，幅度 4px / 2px
                  final double gazeDx = 4.0 * math.sin(phase * 0.5);
                  final double gazeDy = 2.0 * math.cos(phase * 0.4);

                  // 动作联动
                  // 思考：头部左右偏摆 ±3°
                  // 说话：快速点头 ±5px（3x 频率）
                  // 倾听：前倾 3% 缩放
                  double rot = 0.0;
                  double actionDy = 0.0;
                  double actionScale = 1.0;
                  if (thinking) {
                    rot = 3.0 * math.pi / 180 * math.sin(phase * 1.5);
                  } else if (speaking) {
                    actionDy = 5.0 * math.sin(phase * 3).abs();
                  } else if (listening) {
                    actionScale = 1.03;
                  }

                  return Transform.translate(
                    offset: Offset(gazeDx, breathDy + actionDy + gazeDy),
                    child: Transform.rotate(
                      angle: rot,
                      child: Transform.scale(
                        scale: breathScale * actionScale,
                        child: Transform.scale(
                          scaleY: blinkY,
                          child: child,
                        ),
                      ),
                    ),
                  );
                },
                child: AnimatedSwitcher(
                  duration: const Duration(milliseconds: 500),
                  switchInCurve: Curves.easeOut,
                  switchOutCurve: Curves.easeIn,
                  child: KeyedSubtree(
                    // 静态立绘按情绪键切换以触发 cross-fade；
                    // Live2D / PseudoLive2D 保持挂载，情绪/动作由内部状态平滑过渡。
                    key: ValueKey<String>(avatar.kind == 'static'
                        ? presentation.emotion.key
                        : avatar.kind),
                    child: avatar.build(
                      context,
                      presentation.copyWith(action: action),
                    ),
                  ),
                ),
              ),
            ],
          ),
        );
      },
    );
  }
}

/// 情绪氛围光晕：角色身后的柔和情绪色光，说话时脉动增强。
class _AmbientGlow extends StatelessWidget {
  const _AmbientGlow({
    required this.accent,
    required this.idle,
    required this.speaking,
  });

  final Color accent;
  final Animation<double> idle;
  final bool speaking;

  @override
  Widget build(BuildContext context) {
    return AnimatedBuilder(
      animation: idle,
      builder: (BuildContext context, Widget? child) {
        final double opacity = ambientGlowOpacity(idle.value, speaking);
        return Container(
          decoration: BoxDecoration(
            shape: BoxShape.circle,
            gradient: RadialGradient(
              colors: <Color>[
                accent.withValues(alpha: opacity),
                accent.withValues(alpha: opacity * 0.4),
                Colors.transparent,
              ],
              stops: const <double>[0.0, 0.5, 1.0],
            ),
          ),
        );
      },
    );
  }
}

/// 思考粒子：思考时缓慢上浮的小点，体现"正在运转"。
class ThinkingParticles extends StatelessWidget {
  const ThinkingParticles({
    required this.accent,
    required this.idle,
    super.key,
  });

  final Color accent;
  final Animation<double> idle;

  static const List<_ParticleSpec> _specs = <_ParticleSpec>[
    _ParticleSpec(x: -0.25, delay: 0.0, size: 4),
    _ParticleSpec(x: 0.15, delay: 0.2, size: 3),
    _ParticleSpec(x: 0.3, delay: 0.4, size: 5),
    _ParticleSpec(x: -0.1, delay: 0.6, size: 3.5),
    _ParticleSpec(x: 0.05, delay: 0.8, size: 4),
  ];

  @override
  Widget build(BuildContext context) {
    return AnimatedBuilder(
      animation: idle,
      builder: (BuildContext context, Widget? child) {
        return CustomPaint(
          painter: _ParticlePainter(
            accent: accent,
            t: idle.value,
            specs: _specs,
          ),
        );
      },
    );
  }
}

class _ParticleSpec {
  const _ParticleSpec({
    required this.x,
    required this.delay,
    required this.size,
  });

  final double x; // 水平位置比例 -0.5~0.5
  final double delay; // 相位延迟 0~1
  final double size; // 粒子半径
}

class _ParticlePainter extends CustomPainter {
  _ParticlePainter({
    required this.accent,
    required this.t,
    required this.specs,
  });

  final Color accent;
  final double t;
  final List<_ParticleSpec> specs;

  @override
  void paint(Canvas canvas, Size size) {
    for (final _ParticleSpec spec in specs) {
      // 粒子从下方向上浮，透明度随相位变化
      final double phase = ((t + spec.delay) % 1.0);
      final double y = size.height * (0.85 - phase * 0.7);
      final double x = size.width * (0.5 + spec.x + 0.05 * math.sin(phase * 2 * math.pi));
      final double opacity = (0.0 + 0.6 * math.sin(phase * math.pi)).clamp(0.0, 0.6);
      final Paint paint = Paint()..color = accent.withValues(alpha: opacity);
      canvas.drawCircle(Offset(x, y), spec.size, paint);
    }
  }

  @override
  bool shouldRepaint(covariant _ParticlePainter oldDelegate) =>
      oldDelegate.t != t || oldDelegate.accent != accent;
}

// ---------------------------------------------------------------------------
// 可单元测试的纯函数（视觉层逻辑与 widget 树分离）
// ---------------------------------------------------------------------------

/// 眨眼曲线：在周期 70%-74% 处快速闭眼再睁开。
///
/// 返回垂直缩放因子，1.0 为常态，最低 0.70（闭眼最紧，明显可感）。
/// 输入 t 为 [0, 1) 的周期相位。
double blinkScale(double t) {
  const double center = 0.72;
  const double halfWidth = 0.02;
  final double dist = (t - center).abs();
  if (dist > halfWidth) return 1.0;
  final double k = 1.0 - dist / halfWidth; // 0→1→0
  return 1.0 - 0.30 * k;
}

/// 氛围光晕不透明度：呼吸基调和说话脉动。
///
/// 不说话时随呼吸在 0.25~0.45 间浮动（明显可见）；
/// 说话时叠加 2x 频率的脉动，最高可达 0.70（上限 0.8）。
/// 输入 t 为 [0, 1) 的周期相位。
double ambientGlowOpacity(double t, bool speaking) {
  final double breath = math.sin(t * 2 * math.pi);
  final double pulse =
      speaking ? 0.5 + 0.5 * math.sin(t * 4 * math.pi) : 0.0;
  return (0.35 + 0.10 * breath + 0.25 * pulse).clamp(0.0, 0.8);
}
