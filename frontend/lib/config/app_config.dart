import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// 运行时连接配置。
///
/// 通过 shared_preferences 持久化（Windows 注册表 / Android SharedPreferences /
/// Web localStorage），启动时 [load]，任何 [update] 自动写回。
/// 注意：token 以明文保存在本机，仅适合本地回环开发场景。
class AppConfig extends ChangeNotifier {
  AppConfig._();

  static final AppConfig instance = AppConfig._();

  static const String _keyHost = 'elysia.host';
  static const String _keyPort = 'elysia.port';
  static const String _keyToken = 'elysia.token';
  static const String _keyUseTls = 'elysia.use_tls';
  static const String _keyPortraitPath = 'elysia.portrait_path';
  static const String _keyUseLive2D = 'elysia.use_live2d';
  static const String _keyLive2DModelDir = 'elysia.live2d_model_dir';
  static const String _keyLive2DModelFile = 'elysia.live2d_model_file';

  /// Web 端默认取页面来源主机（本地开发与后端同机）；
  /// localhost 可能解析为 IPv6 ::1 而后端只绑定 127.0.0.1，故做映射。
  static String get _defaultHost {
    final String host = Uri.base.host;
    if (host.isEmpty) {
      return '127.0.0.1';
    }
    return host == 'localhost' ? '127.0.0.1' : host;
  }

  String host = _defaultHost;
  int port = 8765;

  /// 反向代理终止 TLS 时启用；HTTP 客户端与 WebSocket 同步使用安全连接。
  bool useTls = kIsWeb && Uri.base.scheme == 'https';

  /// 与后端 DH_API_TOKEN 一致；留空表示后端未启用鉴权。
  String token = '';

  /// 本地立绘图片路径（Windows）；留空时使用内置素材或占位提示。
  String portraitPath = '';

  /// 是否使用 Live2D 模型（Windows）；关闭时使用伪 Live2D 立绘。
  bool useLive2D = false;

  /// Live2D 模型目录（Flutter asset 相对路径，如 assets/live2d/custom）。
  String live2dModelDir = 'assets/live2d/custom';

  /// Live2D 模型 .model3.json 文件名。
  String live2dModelFile = 'model.model3.json';

  String get httpAuthority => '$host:$port';

  String get wsUrl {
    return Uri(
      scheme: useTls ? 'wss' : 'ws',
      host: host.replaceAll(RegExp(r'^\[|\]$'), ''),
      port: port,
      path: '/ws',
      queryParameters: token.isEmpty ? null : <String, String>{'token': token},
    ).toString();
  }

  Uri httpUri(
    String path, [
    Map<String, String> query = const <String, String>{},
  ]) {
    return Uri(
      scheme: useTls ? 'https' : 'http',
      host: host.replaceAll(RegExp(r'^\[|\]$'), ''),
      port: port,
      path: path,
      queryParameters: query.isEmpty ? null : query,
    );
  }

  Map<String, String> get authHeaders => token.isEmpty
      ? const <String, String>{}
      : <String, String>{
          'Authorization': 'Bearer $token',
        };

  /// 启动时读取持久化配置；读取失败时静默回退到默认值。
  Future<void> load() async {
    try {
      final SharedPreferences prefs = await SharedPreferences.getInstance();
      final String? savedHost = prefs.getString(_keyHost);
      final int? savedPort = prefs.getInt(_keyPort);
      final String? savedToken = prefs.getString(_keyToken);
      final bool? savedUseTls = prefs.getBool(_keyUseTls);
      final String? savedPortrait = prefs.getString(_keyPortraitPath);
      final bool? savedUseLive2D = prefs.getBool(_keyUseLive2D);
      final String? savedModelDir = prefs.getString(_keyLive2DModelDir);
      final String? savedModelFile = prefs.getString(_keyLive2DModelFile);
      if (savedHost != null && savedHost.trim().isNotEmpty) {
        host = savedHost.trim();
      }
      if (savedPort != null && savedPort > 0 && savedPort <= 65535) {
        port = savedPort;
      }
      if (savedToken != null) {
        token = savedToken.trim();
      }
      if (savedUseTls != null) {
        useTls = savedUseTls;
      }
      if (savedPortrait != null) {
        portraitPath = savedPortrait.trim();
      }
      if (savedUseLive2D != null) {
        useLive2D = savedUseLive2D;
      }
      if (savedModelDir != null && savedModelDir.trim().isNotEmpty) {
        live2dModelDir = savedModelDir.trim();
      }
      if (savedModelFile != null && savedModelFile.trim().isNotEmpty) {
        live2dModelFile = savedModelFile.trim();
      }
      notifyListeners();
    } catch (error) {
      debugPrint('AppConfig.load failed: $error');
    }
  }

  void update({
    String? host,
    int? port,
    String? token,
    bool? useTls,
    String? portraitPath,
    bool? useLive2D,
    String? live2dModelDir,
    String? live2dModelFile,
  }) {
    if (host != null && host.trim().isNotEmpty) {
      this.host = host.trim();
    }
    if (port != null && port > 0 && port <= 65535) {
      this.port = port;
    }
    if (token != null) {
      this.token = token.trim();
    }
    if (useTls != null) {
      this.useTls = useTls;
    }
    // 立绘路径允许清空（回退到内置素材）
    if (portraitPath != null) {
      this.portraitPath = portraitPath.trim();
    }
    if (useLive2D != null) {
      this.useLive2D = useLive2D;
    }
    if (live2dModelDir != null && live2dModelDir.trim().isNotEmpty) {
      this.live2dModelDir = live2dModelDir.trim();
    }
    if (live2dModelFile != null && live2dModelFile.trim().isNotEmpty) {
      this.live2dModelFile = live2dModelFile.trim();
    }
    notifyListeners();
    unawaited(_persist());
  }

  Future<void> _persist() async {
    try {
      final SharedPreferences prefs = await SharedPreferences.getInstance();
      await prefs.setString(_keyHost, host);
      await prefs.setInt(_keyPort, port);
      await prefs.setString(_keyToken, token);
      await prefs.setBool(_keyUseTls, useTls);
      await prefs.setString(_keyPortraitPath, portraitPath);
      await prefs.setBool(_keyUseLive2D, useLive2D);
      await prefs.setString(_keyLive2DModelDir, live2dModelDir);
      await prefs.setString(_keyLive2DModelFile, live2dModelFile);
    } catch (error) {
      debugPrint('AppConfig.persist failed: $error');
    }
  }
}
