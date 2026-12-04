/// 对话消息角色。
enum ChatRole { user, assistant, system }

/// 一条对话消息（仅用于界面展示，不承载人格逻辑）。
class ChatMessage {
  ChatMessage({
    required this.role,
    required this.text,
    this.id,
    this.clientMessageId,
    DateTime? time,
    this.trustState,
    this.model,
    this.fallback = false,
    this.notes = const <String>[],
    this.sources = const <Map<String, String>>[],
  }) : time = time ?? DateTime.now();

  final ChatRole role;
  final String text;
  String? id;
  final String? clientMessageId;
  final DateTime time;

  /// 主体给出的信任状态（如 TRUSTED / UNKNOWN）。
  final String? trustState;

  /// 实际使用的模型提供方。
  final String? model;

  /// 是否使用了降级/模拟回复。
  final bool fallback;

  /// 后端附加说明（风险、审判建议等）。
  final List<String> notes;

  /// 网页检索后由模型引用的来源链接。
  final List<Map<String, String>> sources;
}
