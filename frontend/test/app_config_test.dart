import 'package:elysia_frontend/config/app_config.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  // AppConfig 是全局单例，测试后恢复默认值避免影响其他用例
  tearDown(() async {
    final AppConfig config = AppConfig.instance;
    config.update(host: '127.0.0.1', port: 8765, token: '', useTls: false);
    await Future<void>.delayed(const Duration(milliseconds: 30));
  });

  test('load：启动时从持久化存储恢复 host/port/token', () async {
    SharedPreferences.setMockInitialValues(<String, Object>{
      'elysia.host': '10.1.1.1',
      'elysia.port': 1234,
      'elysia.token': 'tok-abc',
    });
    final AppConfig config = AppConfig.instance;
    await config.load();

    expect(config.host, '10.1.1.1');
    expect(config.port, 1234);
    expect(config.token, 'tok-abc');
    expect(config.httpAuthority, '10.1.1.1:1234');
    expect(config.authHeaders['Authorization'], 'Bearer tok-abc');
  });

  test('load：无持久化数据时保持默认值，非法数据被忽略', () async {
    SharedPreferences.setMockInitialValues(<String, Object>{
      'elysia.port': 99999, // 越界端口应被忽略
    });
    final AppConfig config = AppConfig.instance;
    await config.load();

    expect(config.port, 8765);
  });

  test('update：保存后写入持久化存储', () async {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    final AppConfig config = AppConfig.instance;
    config.update(host: '192.168.1.8', port: 9000, token: 'tok-xyz');
    // update 内部是 unawaited 异步写回，等待其完成
    await Future<void>.delayed(const Duration(milliseconds: 50));

    final SharedPreferences prefs = await SharedPreferences.getInstance();
    expect(prefs.getString('elysia.host'), '192.168.1.8');
    expect(prefs.getInt('elysia.port'), 9000);
    expect(prefs.getString('elysia.token'), 'tok-xyz');
  });

  test('TLS：HTTP 与 WebSocket 使用安全协议并持久化', () async {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    final AppConfig config = AppConfig.instance;
    config.update(
        host: 'elysia.example', port: 443, token: 'a+b', useTls: true);
    await Future<void>.delayed(const Duration(milliseconds: 50));

    expect(
        config.httpUri('/health').toString(), 'https://elysia.example/health');
    expect(config.wsUrl, 'wss://elysia.example:443/ws?token=a%2Bb');
    final SharedPreferences prefs = await SharedPreferences.getInstance();
    expect(prefs.getBool('elysia.use_tls'), isTrue);
  });

  test('立绘路径：可持久化，也可清空回退内置素材', () async {
    SharedPreferences.setMockInitialValues(<String, Object>{
      'elysia.portrait_path': r'D:\pics\elysia.png',
    });
    final AppConfig config = AppConfig.instance;
    await config.load();
    expect(config.portraitPath, r'D:\pics\elysia.png');

    config.update(portraitPath: '');
    await Future<void>.delayed(const Duration(milliseconds: 50));
    final SharedPreferences prefs = await SharedPreferences.getInstance();
    expect(config.portraitPath, '');
    expect(prefs.getString('elysia.portrait_path'), '');
  });
}
