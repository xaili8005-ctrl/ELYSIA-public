import 'tts_service_interface.dart';

/// 无本地语音能力的环境：如实报告不可用。
class TtsService extends TtsEngine {
  @override
  bool get supported => false;

  @override
  bool get speaking => false;

  @override
  Future<String?> speak(String text) async => '当前平台未启用本地语音播报';

  @override
  Future<void> stop() async {}
}
