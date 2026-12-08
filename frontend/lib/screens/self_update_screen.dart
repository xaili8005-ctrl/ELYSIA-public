import 'package:material_ui/material_ui.dart';

import '../services/api_client.dart';
import '../services/api_client_interface.dart';

class SelfUpdateScreen extends StatefulWidget {
  const SelfUpdateScreen({super.key, this.client});

  final ApiClientBase? client;

  @override
  State<SelfUpdateScreen> createState() => _SelfUpdateScreenState();
}

class _SelfUpdateScreenState extends State<SelfUpdateScreen> {
  late final ApiClientBase _api = widget.client ?? ApiClient();
  late Future<Map<String, dynamic>> _runs;

  @override
  void initState() {
    super.initState();
    _runs = _api.selfUpdateRuns();
  }

  @override
  void dispose() {
    if (widget.client == null) _api.close();
    super.dispose();
  }

  void _reload() {
    final request = _api.selfUpdateRuns();
    setState(() {
      _runs = request;
    });
  }

  void _openRun(String runId) {
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => _RunReportScreen(api: _api, runId: runId),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('自更新早报'),
        actions: [
          IconButton(
            tooltip: '刷新',
            onPressed: _reload,
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: FutureBuilder<Map<String, dynamic>>(
        future: _runs,
        builder: (context, snapshot) {
          if (snapshot.connectionState != ConnectionState.done) {
            return const Center(child: CircularProgressIndicator());
          }
          if (snapshot.hasError) return _loadError(snapshot.error, _reload);
          final data = snapshot.requireData;
          final rows = (data['runs'] as List? ?? const [])
              .whereType<Map<String, dynamic>>()
              .toList();
          return ListView(
            padding: const EdgeInsets.all(16),
            children: [
              if (data['auto_apply_halted'] == true)
                const Card(
                  child: ListTile(
                    leading: Icon(Icons.warning_amber_rounded),
                    title: Text('回滚熔断已触发'),
                  ),
                ),
              Text(data['auto_apply_enabled'] == true ? '自动发布已启用' : '自动发布已关闭'),
              const SizedBox(height: 8),
              if (rows.isEmpty) const ListTile(title: Text('暂无自更新运行')),
              for (final row in rows)
                ListTile(
                  title: Text(row['title']?.toString() ?? ''),
                  subtitle: Text(
                    "${row['run_id']}  ·  ${row['risk']}\n${row['started_at'] ?? ''}",
                  ),
                  trailing: Chip(label: Text(row['status']?.toString() ?? '')),
                  onTap: () => _openRun(row['run_id'] as String),
                ),
            ],
          );
        },
      ),
    );
  }
}

class _RunReportScreen extends StatefulWidget {
  const _RunReportScreen({required this.api, required this.runId});

  final ApiClientBase api;
  final String runId;

  @override
  State<_RunReportScreen> createState() => _RunReportScreenState();
}

class _RunReportScreenState extends State<_RunReportScreen> {
  late Future<Map<String, dynamic>> _detail;

  @override
  void initState() {
    super.initState();
    _detail = widget.api.selfUpdateRun(widget.runId);
  }

  void _reload() {
    final request = widget.api.selfUpdateRun(widget.runId);
    setState(() {
      _detail = request;
    });
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('运行早报')),
      body: FutureBuilder<Map<String, dynamic>>(
        future: _detail,
        builder: (context, snapshot) {
          if (snapshot.connectionState != ConnectionState.done) {
            return const Center(child: CircularProgressIndicator());
          }
          if (snapshot.hasError) return _loadError(snapshot.error, _reload);
          final data = snapshot.requireData;
          final runId = widget.runId;
          final showCommands = data['status'] == 'PENDING_HUMAN' &&
              RegExp(r'^update_run_[0-9a-f]{16}$').hasMatch(runId);
          return ListView(
            padding: const EdgeInsets.all(16),
            children: [
              Text(data['title']?.toString() ?? runId,
                  style: Theme.of(context).textTheme.titleLarge),
              Align(
                alignment: Alignment.centerLeft,
                child: Chip(label: Text(data['status']?.toString() ?? '')),
              ),
              SelectableText(data['report']?.toString() ?? '暂无早报正文'),
              if (showCommands) ...[
                const SizedBox(height: 20),
                const Text('人工审阅命令'),
                const SizedBox(height: 8),
                SelectableText(
                  'python scripts/self_update_admin.py approve $runId --confirm $runId',
                ),
                const SizedBox(height: 8),
                SelectableText(
                  'python scripts/self_update_admin.py reject $runId --reason "填写拒绝原因"',
                ),
              ],
            ],
          );
        },
      ),
    );
  }
}

Widget _loadError(Object? error, VoidCallback retry) {
  final message = switch (error) {
    ApiException(statusCode: 401) => '请在连接设置中检查 API Token',
    ApiException(statusCode: 404) => '当前服务没有对应的早报资源',
    _ => '自更新早报加载失败',
  };
  return Center(
    child: Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        Text(message),
        TextButton(onPressed: retry, child: const Text('重试')),
      ],
    ),
  );
}
