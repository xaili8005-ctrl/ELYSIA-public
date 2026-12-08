import 'dart:convert';

import 'package:material_ui/material_ui.dart';

import '../services/api_client.dart';
import 'self_update_screen.dart';

/// 主体状态界面：展示 /status 的分区快照，并提供记忆检索。
class StatusScreen extends StatefulWidget {
  const StatusScreen({super.key});

  @override
  State<StatusScreen> createState() => _StatusScreenState();
}

class _StatusScreenState extends State<StatusScreen> {
  static const Color _panelColor = Color(0xFF1A1720);

  final ApiClient _api = ApiClient();
  final TextEditingController _query = TextEditingController();

  Map<String, dynamic>? _status;
  List<dynamic> _memories = const <dynamic>[];
  String? _error;
  bool _loading = true;
  bool _searching = false;

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _query.dispose();
    _api.close();
    super.dispose();
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final Map<String, dynamic> data = await _api.status();
      if (!mounted) {
        return;
      }
      setState(() {
        _status = data;
        _loading = false;
      });
    } on ApiException catch (error) {
      if (!mounted) {
        return;
      }
      setState(() {
        _error = error.message;
        _loading = false;
      });
    }
  }

  Future<void> _search() async {
    final String query = _query.text.trim();
    if (query.isEmpty || _searching) {
      return;
    }
    setState(() {
      _searching = true;
      _error = null;
    });
    try {
      final Map<String, dynamic> data = await _api.memories(query);
      if (!mounted) {
        return;
      }
      setState(() {
        final dynamic results = data['results'];
        _memories = results is List ? results : const <dynamic>[];
      });
    } on ApiException catch (error) {
      if (!mounted) {
        return;
      }
      setState(() => _error = error.message);
    } finally {
      if (mounted) {
        setState(() => _searching = false);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('主体状态'),
        actions: <Widget>[
          IconButton(
            tooltip: '刷新',
            onPressed: _loading ? null : _load,
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: RefreshIndicator(
        onRefresh: _load,
        child: ListView(
          padding: const EdgeInsets.only(bottom: 24),
          children: <Widget>[
            ListTile(
              leading: const Icon(Icons.description_outlined),
              title: const Text('自更新早报'),
              trailing: const Icon(Icons.chevron_right),
              onTap: () => Navigator.of(context).push(
                MaterialPageRoute<void>(builder: (_) => const SelfUpdateScreen()),
              ),
            ),
            if (_loading)
              const Padding(
                padding: EdgeInsets.all(32),
                child: Center(child: CircularProgressIndicator()),
              ),
            if (_error != null) _errorCard(_error!),
            if (!_loading && _status != null) ...<Widget>[
              const _SectionTitle('记忆检索'),
              _searchCard(),
              const SizedBox(height: 8),
              ..._memoryCards(),
              const _SectionTitle('状态快照'),
              ..._status!.entries.map(
                (MapEntry<String, dynamic> entry) =>
                    _jsonTile(entry.key, entry.value),
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _errorCard(String message) {
    return Card(
      color: const Color(0xFF3A1F26),
      margin: const EdgeInsets.fromLTRB(12, 12, 12, 4),
      child: ListTile(
        leading: const Icon(Icons.error_outline, color: Color(0xFFFF8A80)),
        title: Text(message, style: const TextStyle(fontSize: 13)),
        trailing: TextButton(onPressed: _load, child: const Text('重试')),
      ),
    );
  }

  Widget _searchCard() {
    return Card(
      color: _panelColor,
      margin: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Row(
          children: <Widget>[
            Expanded(
              child: TextField(
                controller: _query,
                textInputAction: TextInputAction.search,
                onSubmitted: (String _) => _search(),
                decoration: const InputDecoration(
                  hintText: '输入关键词，检索主体记忆',
                  isDense: true,
                  border: OutlineInputBorder(),
                ),
              ),
            ),
            const SizedBox(width: 8),
            FilledButton(
              onPressed: _searching ? null : _search,
              child: _searching
                  ? const SizedBox(
                      width: 16,
                      height: 16,
                      child: CircularProgressIndicator(strokeWidth: 2),
                    )
                  : const Text('检索'),
            ),
          ],
        ),
      ),
    );
  }

  List<Widget> _memoryCards() {
    if (_memories.isEmpty) {
      return const <Widget>[];
    }
    return _memories.map((dynamic item) {
      final Map<dynamic, dynamic> memory =
          item is Map ? item : const <dynamic, dynamic>{};
      final String content =
          (memory['content'] ?? memory['summary'] ?? '').toString();
      final String sourceType = (memory['source_type'] ?? '').toString();
      final String confidence = (memory['confidence'] ?? '').toString();
      final String score = (memory['score'] ?? '').toString();
      return Card(
        color: _panelColor,
        margin: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
        child: Padding(
          padding: const EdgeInsets.all(12),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: <Widget>[
              Text(content,
                  style: const TextStyle(fontSize: 13.5, height: 1.5)),
              const SizedBox(height: 8),
              Wrap(
                spacing: 6,
                runSpacing: 6,
                children: <Widget>[
                  if (sourceType.isNotEmpty) _tag('来源 $sourceType'),
                  if (confidence.isNotEmpty) _tag('可信度 $confidence'),
                  if (score.isNotEmpty) _tag('匹配 $score'),
                ],
              ),
            ],
          ),
        ),
      );
    }).toList();
  }

  Widget _tag(String text) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
      decoration: BoxDecoration(
        color: const Color(0xFF2C2537),
        borderRadius: BorderRadius.circular(8),
      ),
      child: Text(
        text,
        style: TextStyle(
          fontSize: 11,
          color: Colors.white.withValues(alpha: 0.6),
        ),
      ),
    );
  }

  Widget _jsonTile(String title, dynamic value) {
    final String pretty = const JsonEncoder.withIndent('  ').convert(value);
    return Card(
      color: _panelColor,
      margin: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
      child: ExpansionTile(
        title: Text(title, style: const TextStyle(fontSize: 14)),
        subtitle: Text(
          _summary(value),
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: TextStyle(
            fontSize: 11.5,
            color: Colors.white.withValues(alpha: 0.45),
          ),
        ),
        childrenPadding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
        expandedCrossAxisAlignment: CrossAxisAlignment.start,
        children: <Widget>[
          SelectableText(
            pretty,
            style: const TextStyle(
              fontFamily: 'monospace',
              fontSize: 12,
              height: 1.45,
            ),
          ),
        ],
      ),
    );
  }

  String _summary(dynamic value) {
    if (value is Map) {
      return '${value.length} 个字段';
    }
    if (value is List) {
      return '${value.length} 项';
    }
    return value.toString();
  }
}

class _SectionTitle extends StatelessWidget {
  const _SectionTitle(this.text);

  final String text;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 18, 16, 4),
      child: Text(
        text,
        style: TextStyle(
          fontSize: 12,
          letterSpacing: 1,
          color: Colors.white.withValues(alpha: 0.5),
        ),
      ),
    );
  }
}
