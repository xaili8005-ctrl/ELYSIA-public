import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:material_ui/material_ui.dart';

import '../config/app_config.dart';

class _ReviewException implements Exception {
  _ReviewException(this.message, {this.statusCode});

  final String message;
  final int? statusCode;

  @override
  String toString() => message;
}

typedef GroupReviewRequestHandler = Future<Map<String, dynamic>> Function(
  String method,
  String path, {
  Map<String, dynamic>? body,
});

class GroupReviewScreen extends StatefulWidget {
  const GroupReviewScreen({super.key, this.requestHandler});

  final GroupReviewRequestHandler? requestHandler;

  @override
  State<GroupReviewScreen> createState() => _GroupReviewScreenState();
}

class _GroupReviewScreenState extends State<GroupReviewScreen> {
  final AppConfig _config = AppConfig.instance;
  final TextEditingController _token = TextEditingController();
  final HttpClient _client = HttpClient();

  int _tab = 0;
  String _status = 'PENDING_REVIEW';
  final List<bool> _busyByTab = <bool>[false, false, false];
  final List<int> _requestGenerationByTab = <int>[0, 0, 0];

  bool get _busy => _busyByTab[_tab];
  String? _error;
  List<Map<String, dynamic>> _items = [];
  List<Map<String, dynamic>> _policies = [];
  List<Map<String, dynamic>> _audit = [];

  @override
  void dispose() {
    _token.dispose();
    _client.close(force: true);
    super.dispose();
  }

  Uri _uri(String path) {
    final host = _config.host.replaceAll(RegExp(r'^\[|\]$'), '');
    final address = InternetAddress.tryParse(host);
    if (host.toLowerCase() != 'localhost' && !(address?.isLoopback ?? false)) {
      throw _ReviewException('审阅 token 只能发送到本机回环地址');
    }
    final parsed = Uri.parse(path);
    return Uri(
      scheme: _config.useTls ? 'https' : 'http',
      host: host,
      port: _config.port,
      path: parsed.path,
      query: parsed.hasQuery ? parsed.query : null,
    );
  }

  Future<Map<String, dynamic>> _request(
    String method,
    String path, {
    Map<String, dynamic>? body,
  }) async {
    if (_token.text.trim().length < 16) {
      throw _ReviewException('请输入至少 16 字符的独立审阅 token');
    }
    final handler = widget.requestHandler;
    if (handler != null) {
      return handler(method, path, body: body);
    }
    final request = await _client.openUrl(method, _uri(path)).timeout(
          const Duration(seconds: 15),
        );
    request.headers.set(
      HttpHeaders.authorizationHeader,
      'Bearer ${_token.text.trim()}',
    );
    if (body != null) {
      final bytes = utf8.encode(jsonEncode(body));
      request.headers.contentType = ContentType.json;
      request.contentLength = bytes.length;
      request.add(bytes);
    }
    final response = await request.close().timeout(const Duration(seconds: 20));
    final text = await response.transform(utf8.decoder).join().timeout(
          const Duration(seconds: 20),
        );
    Map<String, dynamic> decoded = const <String, dynamic>{};
    if (text.isNotEmpty) {
      final raw = jsonDecode(text);
      if (raw is Map<String, dynamic>) {
        decoded = raw;
      }
    }
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw _ReviewException(
        decoded['error']?.toString() ?? '审阅请求失败',
        statusCode: response.statusCode,
      );
    }
    return decoded;
  }

  String _mapReviewError(Object error) {
    if (error is _ReviewException) return error.message;
    if (error is TimeoutException) return '审阅请求超时';
    if (error is SocketException) return '无法连接后端，请检查连接设置';
    if (error is HttpException) return 'HTTP 连接异常';
    if (error is FormatException) return '后端响应不是合法 JSON';
    return '审阅请求失败：$error';
  }

  Future<void> _load({bool force = false}) async {
    final int tab = _tab;
    if (_busyByTab[tab] && !force) {
      return;
    }
    final int generation = ++_requestGenerationByTab[tab];
    setState(() {
      _busyByTab[tab] = true;
      _error = null;
    });
    try {
      if (tab == 0) {
        final path = _status == 'ALL'
            ? '/admin/qq-group/materials?limit=100'
            : '/admin/qq-group/materials?status=$_status&limit=100';
        final result = await _request('GET', path);
        if (!mounted || generation != _requestGenerationByTab[tab]) {
          return;
        }
        setState(() => _items = _maps(result['items']));
      } else if (tab == 1) {
        final result = await _request('GET', '/admin/qq-group/policies');
        if (!mounted || generation != _requestGenerationByTab[tab]) {
          return;
        }
        setState(() => _policies = _maps(result['items']));
      } else {
        final result =
            await _request('GET', '/admin/qq-group/audits?limit=100');
        if (!mounted || generation != _requestGenerationByTab[tab]) {
          return;
        }
        setState(() => _audit = _maps(result['items']));
      }
    } catch (error) {
      if (mounted &&
          generation == _requestGenerationByTab[tab] &&
          tab == _tab) {
        setState(() => _error = _mapReviewError(error));
      }
    } finally {
      if (mounted && generation == _requestGenerationByTab[tab]) {
        setState(() => _busyByTab[tab] = false);
      }
    }
  }

  List<Map<String, dynamic>> _maps(Object? value) {
    if (value is! List) return [];
    return value.whereType<Map<String, dynamic>>().toList();
  }

  Future<bool> _confirm(String title, String text) async {
    return await showDialog<bool>(
          context: context,
          builder: (context) => AlertDialog(
            title: Text(title),
            content: Text(text),
            actions: [
              TextButton(
                onPressed: () => Navigator.pop(context, false),
                child: const Text('取消'),
              ),
              FilledButton(
                onPressed: () => Navigator.pop(context, true),
                child: const Text('确认'),
              ),
            ],
          ),
        ) ??
        false;
  }

  ({int tab, int generation}) _beginReviewAction() {
    final int tab = _tab;
    final int generation = ++_requestGenerationByTab[tab];
    setState(() {
      _busyByTab[tab] = true;
      _error = null;
    });
    return (tab: tab, generation: generation);
  }

  bool _isCurrentReviewAction(int tab, int generation) =>
      mounted && tab == _tab && generation == _requestGenerationByTab[tab];

  void _finishReviewAction(int tab, int generation) {
    if (mounted && generation == _requestGenerationByTab[tab]) {
      setState(() => _busyByTab[tab] = false);
    }
  }

  void _failReviewAction(int tab, int generation, Object error) {
    if (_isCurrentReviewAction(tab, generation)) {
      setState(() => _error = _mapReviewError(error));
    }
  }

  Future<void> _materialAction(
    Map<String, dynamic> material,
    String action,
  ) async {
    final id = material['id'].toString();
    final version = material['version'] as int;
    final labels = {
      'approve': ('批准材料', '批准后只写入学习专用低置信假设，不进入私聊检索。'),
      'reject': ('拒绝材料', '拒绝后清除提取草稿。'),
      'revoke': ('撤销材料', '撤销后删除关联学习记忆。'),
      'withdraw': ('撤回材料', '撤回后清除预审原文或草稿。'),
    };
    final label = labels[action]!;
    if (!await _confirm(label.$1, label.$2)) return;
    final operation = _beginReviewAction();
    try {
      final suffix = action == 'withdraw' ? 'withdraw' : 'decision';
      final body = action == 'withdraw'
          ? <String, dynamic>{'expected_version': version}
          : <String, dynamic>{
              'decision': action,
              'expected_version': version,
            };
      await _request('POST', '/admin/qq-group/materials/$id/$suffix',
          body: body);
      if (!mounted ||
          !_isCurrentReviewAction(operation.tab, operation.generation)) {
        return;
      }
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('${label.$1}完成')),
      );
      await _load(force: true);
    } catch (error) {
      _failReviewAction(operation.tab, operation.generation, error);
    } finally {
      _finishReviewAction(operation.tab, operation.generation);
    }
  }

  Future<void> _policyState(Map<String, dynamic> policy, bool enabled) async {
    if (enabled && policy['enabled'] != 1) {
      final confirmed = await _confirm(
        '启用群学习',
        '群键：${policy['group_key']}\n启用后仅接收显式命令提交，并调用模型提取；不会自动采样群聊。',
      );
      if (!confirmed) return;
    }
    final operation = _beginReviewAction();
    try {
      await _request(
        'POST',
        '/admin/qq-group/policies/${policy['group_key']}/state',
        body: <String, dynamic>{
          'enabled': enabled,
          'expected_version': policy['policy_version'],
        },
      );
      if (!mounted ||
          !_isCurrentReviewAction(operation.tab, operation.generation)) {
        return;
      }
      await _load(force: true);
    } catch (error) {
      _failReviewAction(operation.tab, operation.generation, error);
    } finally {
      _finishReviewAction(operation.tab, operation.generation);
    }
  }

  Future<void> _policyRevoke(Map<String, dynamic> policy) async {
    if (!await _confirm('撤销群策略', '这会停用该群并删除其已批准的学习假设。')) return;
    final operation = _beginReviewAction();
    try {
      await _request(
        'POST',
        '/admin/qq-group/policies/${policy['group_key']}/revoke',
        body: <String, dynamic>{'expected_version': policy['policy_version']},
      );
      if (!mounted ||
          !_isCurrentReviewAction(operation.tab, operation.generation)) {
        return;
      }
      await _load(force: true);
    } catch (error) {
      _failReviewAction(operation.tab, operation.generation, error);
    } finally {
      _finishReviewAction(operation.tab, operation.generation);
    }
  }

  Future<void> _createPolicy() async {
    final now = DateTime.now();
    final groupId = TextEditingController();
    final noticeVersion = TextEditingController(text: 'notice-1');
    final noticeText = TextEditingController();
    final announced = TextEditingController(
      text: now.subtract(const Duration(days: 2)).toIso8601String(),
    );
    final objection = TextEditingController(
      text: now.subtract(const Duration(days: 1)).toIso8601String(),
    );
    final withdrawal = TextEditingController(text: '联系群管理员撤回');
    final authorized = TextEditingController(
      text: now.subtract(const Duration(days: 2)).toIso8601String(),
    );
    bool enabled = false;
    ({int tab, int generation})? operation;
    try {
      final values = await showDialog<Map<String, dynamic>>(
        context: context,
        builder: (context) => StatefulBuilder(
          builder: (context, setDialog) => AlertDialog(
            title: const Text('新建群学习策略'),
            content: SizedBox(
              width: 520,
              child: SingleChildScrollView(
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    TextField(
                      controller: groupId,
                      decoration:
                          const InputDecoration(labelText: '真实群号（仅用于派生，不保存）'),
                    ),
                    TextField(
                      controller: noticeVersion,
                      decoration: const InputDecoration(labelText: '公告版本'),
                    ),
                    TextField(
                      controller: noticeText,
                      maxLines: 3,
                      decoration:
                          const InputDecoration(labelText: '公告正文（仅保存哈希）'),
                    ),
                    TextField(
                      controller: announced,
                      decoration: const InputDecoration(labelText: '公告时间 ISO'),
                    ),
                    TextField(
                      controller: objection,
                      decoration: const InputDecoration(labelText: '异议期结束 ISO'),
                    ),
                    TextField(
                      controller: withdrawal,
                      decoration: const InputDecoration(labelText: '撤回路径'),
                    ),
                    TextField(
                      controller: authorized,
                      decoration:
                          const InputDecoration(labelText: '管理员授权时间 ISO'),
                    ),
                    SwitchListTile(
                      contentPadding: EdgeInsets.zero,
                      title: const Text('异议期结束后启用'),
                      value: enabled,
                      onChanged: (value) => setDialog(() => enabled = value),
                    ),
                  ],
                ),
              ),
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.pop(context),
                child: const Text('取消'),
              ),
              FilledButton(
                onPressed: () => Navigator.pop(context, <String, dynamic>{
                  'group_id': groupId.text.trim(),
                  'notice_version': noticeVersion.text.trim(),
                  'notice_text': noticeText.text.trim(),
                  'announced_at': announced.text.trim(),
                  'objection_until': objection.text.trim(),
                  'withdrawal_route': withdrawal.text.trim(),
                  'admin_authorized_at': authorized.text.trim(),
                  'enabled': enabled,
                }),
                child: const Text('创建'),
              ),
            ],
          ),
        ),
      );
      if (values == null) return;
      operation = _beginReviewAction();
      final policy = await _request('POST', '/admin/qq-group/policies', body: {
        'group_id': values['group_id'],
      });
      if (!mounted ||
          !_isCurrentReviewAction(operation.tab, operation.generation)) {
        return;
      }
      await _request(
        'POST',
        '/admin/qq-group/policies/${policy['group_key']}',
        body: <String, dynamic>{
          'notice_version': values['notice_version'],
          'notice_text': values['notice_text'],
          'announced_at': values['announced_at'],
          'objection_until': values['objection_until'],
          'withdrawal_route': values['withdrawal_route'],
          'admin_authorized_at': values['admin_authorized_at'],
          'enabled': values['enabled'],
          'expected_version': policy['policy_version'],
        },
      );
      if (!mounted ||
          !_isCurrentReviewAction(operation.tab, operation.generation)) {
        return;
      }
      await _load(force: true);
    } catch (error) {
      if (operation != null) {
        _failReviewAction(operation.tab, operation.generation, error);
      }
    } finally {
      groupId.dispose();
      noticeVersion.dispose();
      noticeText.dispose();
      announced.dispose();
      objection.dispose();
      withdrawal.dispose();
      authorized.dispose();
      if (operation != null) {
        _finishReviewAction(operation.tab, operation.generation);
      }
    }
  }

  Widget _materialCard(Map<String, dynamic> material) {
    final draft = material['draft'];
    final title =
        draft is Map ? draft['title']?.toString() ?? '未命名材料' : '未提取材料';
    final statement = draft is Map
        ? draft['statement']?.toString() ?? ''
        : material['input_text'] ?? '';
    final status = material['status'].toString();
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(title, style: Theme.of(context).textTheme.titleMedium),
            const SizedBox(height: 8),
            Text(statement),
            const SizedBox(height: 8),
            Text(
                '状态：$status  ｜版本：${material['version']}  ｜群键：${material['group_key']}'),
            if (draft is Map) Text('置信度：${draft['confidence']}'),
            const SizedBox(height: 12),
            Wrap(
              spacing: 8,
              children: [
                if (status == 'PENDING_REVIEW') ...[
                  FilledButton(
                    onPressed: _busy
                        ? null
                        : () => _materialAction(material, 'approve'),
                    child: const Text('批准'),
                  ),
                  OutlinedButton(
                    onPressed: _busy
                        ? null
                        : () => _materialAction(material, 'reject'),
                    child: const Text('拒绝'),
                  ),
                ],
                if (status == 'APPROVED')
                  OutlinedButton(
                    onPressed: _busy
                        ? null
                        : () => _materialAction(material, 'revoke'),
                    child: const Text('撤销并删除记忆'),
                  ),
                if (const {'RECEIVED', 'EXTRACTING', 'PENDING_REVIEW'}
                    .contains(status))
                  TextButton(
                    onPressed: _busy
                        ? null
                        : () => _materialAction(material, 'withdraw'),
                    child: const Text('撤回'),
                  ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _policyCard(Map<String, dynamic> policy) {
    final revoked = policy['revoked_at'] != null;
    return Card(
      child: ListTile(
        title: Text(policy['group_key'].toString()),
        subtitle: Text(
          '版本 ${policy['policy_version']} ｜${revoked ? '已撤销' : policy['enabled'] == 1 ? '已启用' : '已停用'}',
        ),
        trailing: Wrap(
          children: [
            if (!revoked)
              Switch(
                value: policy['enabled'] == 1,
                onChanged:
                    _busy ? null : (value) => _policyState(policy, value),
              ),
            if (!revoked)
              TextButton(
                onPressed: _busy ? null : () => _policyRevoke(policy),
                child: const Text('撤销'),
              ),
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('群学习人工审阅'),
        actions: [
          IconButton(
            onPressed: _busy ? null : _load,
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: Column(
        children: [
          Padding(
            padding: const EdgeInsets.all(16),
            child: TextField(
              controller: _token,
              obscureText: true,
              decoration: InputDecoration(
                labelText: '独立审阅 token',
                helperText: '对应 DH_QQ_GROUP_LEARNING_REVIEW_TOKEN，仅本次运行保留',
                border: const OutlineInputBorder(),
                suffixIcon: IconButton(
                  onPressed: _busy ? null : _load,
                  icon: const Icon(Icons.login),
                ),
              ),
            ),
          ),
          if (_error != null)
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 16),
              child: Text(_error!,
                  style: TextStyle(color: Theme.of(context).colorScheme.error)),
            ),
          if (_tab == 0)
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 16),
              child: DropdownButton<String>(
                value: _status,
                items: const [
                  DropdownMenuItem(value: 'PENDING_REVIEW', child: Text('待审')),
                  DropdownMenuItem(value: 'APPROVED', child: Text('已批准')),
                  DropdownMenuItem(value: 'RECEIVED', child: Text('待提取')),
                  DropdownMenuItem(value: 'ALL', child: Text('全部')),
                ],
                onChanged: _busy
                    ? null
                    : (value) {
                        setState(() => _status = value!);
                        _load();
                      },
              ),
            ),
          if (_busy) const LinearProgressIndicator(),
          Expanded(
            child: _tab == 0
                ? ListView(children: _items.map(_materialCard).toList())
                : _tab == 1
                    ? ListView(children: _policies.map(_policyCard).toList())
                    : ListView(
                        children: _audit
                            .map((event) => ListTile(
                                  title: Text(event['event_type'].toString()),
                                  subtitle: Text(
                                      '${event['actor']} ｜${event['result'] ?? ''}'),
                                  trailing:
                                      Text(event['created_at'].toString()),
                                ))
                            .toList(),
                      ),
          ),
        ],
      ),
      floatingActionButton: _tab == 1 && !_busy
          ? FloatingActionButton.extended(
              onPressed: _createPolicy,
              icon: const Icon(Icons.add),
              label: const Text('新建群策略'),
            )
          : null,
      bottomNavigationBar: NavigationBar(
        selectedIndex: _tab,
        onDestinationSelected: (value) {
          setState(() => _tab = value);
          _load();
        },
        destinations: const [
          NavigationDestination(icon: Icon(Icons.inbox_outlined), label: '材料'),
          NavigationDestination(
              icon: Icon(Icons.policy_outlined), label: '群策略'),
          NavigationDestination(
              icon: Icon(Icons.receipt_long_outlined), label: '审计'),
        ],
      ),
    );
  }
}
