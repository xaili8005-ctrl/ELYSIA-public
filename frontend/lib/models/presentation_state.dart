/// 表现层状态（手册 10.1）：由后端下发，前端只负责呈现。
///
/// 前端不得通过修改本对象反向影响主体人格或情绪；
/// 思考/说话等瞬时动作只在界面临时覆盖，不写回后端。
enum PresentationAction { idle, listening, thinking, speaking }

/// 服务端语音能力（本地播报状态由前端 TtsService 自管）。
enum SpeechState { unavailable, ready, speaking }

/// 当前主导情绪与稳定的表现键。
class EmotionView {
  const EmotionView({required this.dominant, required this.key});

  static const EmotionView unknown = EmotionView(dominant: '平静', key: 'calm');

  /// 主导情绪的中文描述，直接展示给用户。
  final String dominant;

  /// 表现键：calm / happy / focused / tired / tense / frustrated / low
  final String key;

  factory EmotionView.fromJson(Object? json) {
    if (json is! Map) {
      return unknown;
    }
    final String dominant = (json['dominant'] ?? '').toString();
    final String key = (json['key'] ?? '').toString();
    if (dominant.isEmpty && key.isEmpty) {
      return unknown;
    }
    return EmotionView(
      dominant: dominant.isEmpty ? unknown.dominant : dominant,
      key: key.isEmpty ? unknown.key : key,
    );
  }
}

class PresentationState {
  const PresentationState({
    this.emotion = EmotionView.unknown,
    this.expression = '',
    this.action = PresentationAction.idle,
    this.speech = SpeechState.unavailable,
    this.special = false,
  });

  static const PresentationState idle = PresentationState();

  final EmotionView emotion;

  /// 当前表达内容（最近一次回复），供语音层与字幕使用。
  final String expression;

  final PresentationAction action;
  final SpeechState speech;

  /// 是否展示特殊内容（素材与许可就绪前后端恒为 false）。
  final bool special;

  PresentationState copyWith({
    EmotionView? emotion,
    String? expression,
    PresentationAction? action,
    SpeechState? speech,
    bool? special,
  }) {
    return PresentationState(
      emotion: emotion ?? this.emotion,
      expression: expression ?? this.expression,
      action: action ?? this.action,
      speech: speech ?? this.speech,
      special: special ?? this.special,
    );
  }

  /// 解析失败返回 null，由调用方保留上一个有效状态。
  static PresentationState? tryParse(Object? json) {
    if (json is! Map) {
      return null;
    }
    return PresentationState(
      emotion: EmotionView.fromJson(json['emotion']),
      expression: (json['expression'] ?? '').toString(),
      action: _action(json['action']),
      speech: _speech(json['speech']),
      special: json['special'] == true,
    );
  }

  static PresentationAction _action(Object? value) =>
      switch (value?.toString()) {
        'listening' => PresentationAction.listening,
        'thinking' => PresentationAction.thinking,
        'speaking' => PresentationAction.speaking,
        _ => PresentationAction.idle,
      };

  static SpeechState _speech(Object? value) => switch (value?.toString()) {
        'ready' => SpeechState.ready,
        'speaking' => SpeechState.speaking,
        _ => SpeechState.unavailable,
      };
}
