/// HTTP 客户端平台入口：按编译目标选择实现。
///
/// 原生端（Windows/Android）走 dart:io HttpClient；
/// Web 端走 dart:html HttpRequest。接口签名一致，界面层无感知。
library;

export 'api_client_interface.dart' show ApiException;

export 'api_client_stub.dart'
    if (dart.library.io) 'api_client_io.dart'
    if (dart.library.html) 'api_client_web.dart';
