/// 本地语音合成平台入口（手册 10.4）：按编译目标选择实现。
///
/// 原生端（Windows/Android）走 dart:io，Web 端走无能力实现。
/// 接口签名一致，界面层无感知。
library;

export 'tts_service_interface.dart' show TtsEngine;

export 'tts_service_stub.dart'
    if (dart.library.io) 'tts_service_io.dart'
    if (dart.library.html) 'tts_service_web.dart';
