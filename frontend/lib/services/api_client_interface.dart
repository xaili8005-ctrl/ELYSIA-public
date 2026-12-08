import '../config/app_config.dart';

/// 接口调用失败（含网络错误与非 2xx 响应）。
class ApiException implements Exception {
  ApiException(this.message, {this.statusCode});

  final String message;
  final int? statusCode;

  @override
  String toString() => message;
}

/// 平台无关的接口客户端契约（各平台实现类均命名为 ApiClient）。
///
/// 对应后端契约：
///   GET  /health
///   GET  /status
///   GET  /memories?query=&limit=
///   POST /chat {"message": "..."}
///   POST /links/audit              记录链接审查与打开结果
abstract class ApiClientBase {
  ApiClientBase(AppConfig? config) : config = config ?? AppConfig.instance;

  /// 连接配置（构造时已解析默认值，非空）。
  final AppConfig config;

  Future<Map<String, dynamic>> health();

  Future<Map<String, dynamic>> status();
  Future<Map<String, dynamic>> selfUpdateRuns();
  Future<Map<String, dynamic>> selfUpdateRun(String runId);

  Future<Map<String, dynamic>> memories(String query, {int limit = 5});

  Future<Map<String, dynamic>> chat(String message, {String? clientMessageId});

  Future<Map<String, dynamic>> analyzeVideo(String path,
      {String question = ''});

  Future<Map<String, dynamic>> visionSnapshot({String question = ''}) =>
      throw UnimplementedError('visionSnapshot');

  Future<Map<String, dynamic>> visionWatchStatus() =>
      throw UnimplementedError('visionWatchStatus');

  Future<Map<String, dynamic>> visionWatchStart({int? maxMinutes}) =>
      throw UnimplementedError('visionWatchStart');

  Future<Map<String, dynamic>> visionWatchStop() =>
      throw UnimplementedError('visionWatchStop');

  Future<Map<String, dynamic>> visionWatchPreview() =>
      throw UnimplementedError('visionWatchPreview');

  Future<Map<String, dynamic>> auditLinkOpen(Map<String, dynamic> payload);

  void close() {}
}
