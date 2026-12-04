import 'package:flutter/foundation.dart';

/// 本地语音合成契约（手册 10.4）：各平台实现类均命名为 TtsService。
///
/// 语音由前端本地完成，不回写主体状态；
/// 不可用时如实返回原因，不伪装能力。
abstract class TtsEngine extends ChangeNotifier {
  /// 当前平台是否具备本地播报能力。
  bool get supported;

  /// 是否正在播报。
  bool get speaking;

  /// 播报一段文本；成功返回 null，失败返回可直接展示的原因。
  Future<String?> speak(String text);

  /// 打断当前播报。
  Future<void> stop();
}
