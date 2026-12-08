import 'package:material_ui/material_ui.dart';

import '../config/app_config.dart';
import '../services/api_client.dart';

/// 连接设置：主机、端口、鉴权 token。
///
/// 保存后通过 shared_preferences 持久化，重启应用自动恢复。
class SettingsScreen extends StatefulWidget {
  const SettingsScreen({super.key});

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class _SettingsScreenState extends State<SettingsScreen> {
  final AppConfig _config = AppConfig.instance;

  late final TextEditingController _host = TextEditingController(
    text: _config.host,
  );
  late final TextEditingController _port = TextEditingController(
    text: _config.port.toString(),
  );
  late final TextEditingController _token = TextEditingController(
    text: _config.token,
  );
  late final TextEditingController _portrait = TextEditingController(
    text: _config.portraitPath,
  );
  late final TextEditingController _live2dModelDir = TextEditingController(
    text: _config.live2dModelDir,
  );
  late final TextEditingController _live2dModelFile = TextEditingController(
    text: _config.live2dModelFile,
  );

  bool _useLive2D = AppConfig.instance.useLive2D;
  bool _useTls = AppConfig.instance.useTls;

  String? _result;
  bool _testing = false;

  @override
  void dispose() {
    _host.dispose();
    _port.dispose();
    _token.dispose();
    _portrait.dispose();
    _live2dModelDir.dispose();
    _live2dModelFile.dispose();
    super.dispose();
  }

  bool _apply() {
    final String rawHost = _host.text.trim();
    if (rawHost.isEmpty || rawHost.contains('://') || RegExp(r'\s').hasMatch(rawHost)) {
      setState(() => _result = '主机地址格式无效（请填写纯 IP 或域名，勿带 http://）');
      return false;
    }
    final int? port = int.tryParse(_port.text.trim());
    if (port == null || port <= 0 || port > 65535) {
      setState(() => _result = '端口必须是 1-65535 的整数');
      return false;
    }
    try {
      Uri(
        scheme: _useTls ? 'https' : 'http',
        host: rawHost.replaceAll(RegExp(r'^\[|\]$'), ''),
        port: port,
      );
    } on FormatException {
      setState(() => _result = '主机地址格式无效');
      return false;
    }
    _config.update(
      host: _host.text,
      port: port,
      token: _token.text,
      useTls: _useTls,
      portraitPath: _portrait.text,
      useLive2D: _useLive2D,
      live2dModelDir: _live2dModelDir.text,
      live2dModelFile: _live2dModelFile.text,
    );
    return true;
  }

  void _save() {
    if (!_apply()) {
      return;
    }
    setState(() => _result = null);
    ScaffoldMessenger.of(context).showSnackBar(
      const SnackBar(content: Text('已保存，返回对话页后生效')),
    );
  }

  Future<void> _test() async {
    if (!_apply()) {
      return;
    }
    setState(() {
      _testing = true;
      _result = null;
    });
    final ApiClient api = ApiClient();
    try {
      final Map<String, dynamic> health = await api.health();
      if (!mounted) {
        return;
      }
      if (health['ok'] != true) {
        setState(() => _result = '响应异常：$health');
        return;
      }
      // /health 免鉴权，再用 /status 验证 token 是否有效
      try {
        await api.status();
        if (!mounted) {
          return;
        }
        setState(() => _result = '连接成功（鉴权通过）');
      } on ApiException catch (error) {
        if (!mounted) {
          return;
        }
        setState(() => _result = error.statusCode == 401
            ? '服务可达，但鉴权失败：请检查认证 token'
            : '服务可达，状态接口异常：${error.message}');
      }
    } on ApiException catch (error) {
      if (!mounted) {
        return;
      }
      setState(() => _result = '连接失败：${error.message}');
    } finally {
      api.close();
      if (mounted) {
        setState(() => _testing = false);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('连接设置')),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: <Widget>[
          TextField(
            controller: _host,
            decoration: const InputDecoration(
              labelText: '主机',
              helperText: '127.0.0.1 仅本机可连；填电脑热点 IP（如 192.168.137.1）可局域网直连',
              border: OutlineInputBorder(),
            ),
          ),
          const SizedBox(height: 12),
          TextField(
            controller: _port,
            keyboardType: TextInputType.number,
            decoration: const InputDecoration(
              labelText: '端口',
              helperText: '默认 8765，可用 DH_HTTP_PORT 覆盖',
              border: OutlineInputBorder(),
            ),
          ),
          const SizedBox(height: 12),
          SwitchListTile(
            contentPadding: EdgeInsets.zero,
            title: const Text('使用 HTTPS / WSS'),
            subtitle: const Text('仅在反向代理提供有效 TLS 证书时开启；后端本身仍为明文 HTTP/WS'),
            value: _useTls,
            onChanged: (bool value) {
              setState(() => _useTls = value);
            },
          ),
          const SizedBox(height: 12),
          TextField(
            controller: _token,
            obscureText: true,
            decoration: const InputDecoration(
              labelText: '认证 token（可选）',
              helperText: '对应后端环境变量 DH_API_TOKEN，留空表示未启用鉴权',
              border: OutlineInputBorder(),
            ),
          ),
          const SizedBox(height: 12),
          TextField(
            controller: _portrait,
            decoration: const InputDecoration(
              labelText: '立绘图片路径（可选）',
              helperText: 'Windows 本地图片绝对路径（png/jpg/webp），留空使用内置素材；仅用有授权的图',
              border: OutlineInputBorder(),
            ),
          ),
          const SizedBox(height: 12),
          SwitchListTile(
            contentPadding: EdgeInsets.zero,
            title: const Text('使用 Live2D 模型'),
            subtitle: Text(
              _useLive2D
                  ? '开启：Live2D 模型（Hiyori），支持口型同步'
                  : '关闭：静态立绘（爱莉希雅 GIF），按情绪切换',
              style: TextStyle(color: Colors.white.withValues(alpha: 0.5)),
            ),
            value: _useLive2D,
            onChanged: (bool value) {
              setState(() => _useLive2D = value);
            },
          ),
          if (_useLive2D) ...<Widget>[
            const SizedBox(height: 12),
            TextField(
              controller: _live2dModelDir,
              decoration: const InputDecoration(
                labelText: 'Live2D 模型目录',
                helperText:
                    'Flutter asset 相对路径，如 assets/live2d/Hiyori；需在 pubspec.yaml 声明',
                border: OutlineInputBorder(),
              ),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: _live2dModelFile,
              decoration: const InputDecoration(
                labelText: '模型文件名',
                helperText: '.model3.json 文件名，如 Hiyori.model3.json',
                border: OutlineInputBorder(),
              ),
            ),
          ],
          const SizedBox(height: 20),
          Row(
            children: <Widget>[
              Expanded(
                child: OutlinedButton(
                  onPressed: _testing ? null : _test,
                  child: _testing
                      ? const SizedBox(
                          width: 16,
                          height: 16,
                          child: CircularProgressIndicator(strokeWidth: 2),
                        )
                      : const Text('测试连接'),
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: FilledButton(
                  onPressed: _save,
                  child: const Text('保存'),
                ),
              ),
            ],
          ),
          if (_result != null)
            Padding(
              padding: const EdgeInsets.only(top: 16),
              child: Text(
                _result!,
                style: TextStyle(
                  fontSize: 13,
                  color: Colors.white.withValues(alpha: 0.7),
                ),
              ),
            ),
          const SizedBox(height: 24),
          Text(
            '说明：\n'
            '· 配置保存在本机（shared_preferences），重启应用自动恢复。\n'
            '· token 以明文保存在本机，请勿在共享设备上填写。\n'
            '· 默认使用明文 HTTP/WS；跨公网必须通过 HTTPS/WSS 反向代理。\n'
            '· 后端启用 DH_API_TOKEN 后必须填写 token 才能访问数据接口。',
            style: TextStyle(
              fontSize: 12,
              height: 1.6,
              color: Colors.white.withValues(alpha: 0.45),
            ),
          ),
        ],
      ),
    );
  }
}
