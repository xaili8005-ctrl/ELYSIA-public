import 'dart:async';
import 'dart:math';

import 'package:material_ui/material_ui.dart';

import '../config/app_config.dart';
import '../models/chat_message.dart';
import '../models/presentation_state.dart';
import '../presentation/portrait_stage.dart';
import '../security/link_open_coordinator.dart';
import '../services/api_client.dart';
import '../services/tts_service.dart';
import '../services/ws_client.dart';
import 'settings_screen.dart';
import 'status_screen.dart';

/// 对话界面：优先走 WebSocket 实时通道，未连接时回退到 HTTP。
class ChatScreen extends StatefulWidget {
  const ChatScreen({super.key, this.wsClient, this.apiClient});

  final WsClient? wsClient;
  final ApiClient? apiClient;

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen> {
  static const Color _panelColor = Color(0xFF1A1720);
  static const Color _inputColor = Color(0xFF241F2C);
  static const Color _assistantColor = Color(0xFF221E2B);
  static const Color _userColor = Color(0xFF463668);

  late final ApiClient _api;
  late final WsClient _ws;
  final TtsService _tts = TtsService();
  final TextEditingController _input = TextEditingController();
  final ScrollController _scroll = ScrollController();
  final List<ChatMessage> _messages = <ChatMessage>[];
  final Set<String> _handledLinkOpenRequests = <String>{};
  final Random _random = Random.secure();
  late final LinkOpenCoordinator _linkOpenCoordinator = LinkOpenCoordinator(
    audit: _api.auditLinkOpen,
    launch: launchLinkExternally,
    onClosed: _api.close,
  );

  /// 最近一次由后端下发的表现状态（情绪/动作），前端只呈现不回写。
  PresentationState _presentation = PresentationState.idle;

  /// 语音播报默认关闭，避免未预期的发声。
  bool _voiceEnabled = false;

  StreamSubscription<Map<String, dynamic>>? _wsSubscription;
  Timer? _replyTimer;
  bool _waitingReply = false;
  ChatMessage? _pendingUser;
  bool _visionWatching = false;
  bool _togglingVisionWatch = false;
  int _watchGeneration = 0;
  Timer? _watchTimer;

  @override
  void initState() {
    super.initState();
    _api = widget.apiClient ?? ApiClient();
    _ws = widget.wsClient ?? WsClient();
    _wsSubscription = _ws.messages.listen(_onWsMessage);
    _ws.addListener(_onWsStateChanged);
    _tts.addListener(_onVoiceChanged);
    _ws.connect();
  }

  @override
  void dispose() {
    _watchTimer?.cancel();
    _replyTimer?.cancel();
    _wsSubscription?.cancel();
    _ws.removeListener(_onWsStateChanged);
    _ws.dispose();
    _tts.removeListener(_onVoiceChanged);
    _tts.dispose();
    unawaited(_linkOpenCoordinator.close());
    _input.dispose();
    _scroll.dispose();
    super.dispose();
  }

  void _onVoiceChanged() {
    if (!mounted) {
      return;
    }
    setState(() {});
  }

  void _onWsStateChanged() {
    if (!mounted) {
      return;
    }
    setState(() {});
  }

  void _onWsMessage(Map<String, dynamic> data) {
    switch (data['type']) {
      case 'ready':
        _appendSystem('实时通道已就绪');
        // 连接后补一次表现状态，立绘不必等到第一条回复才有情绪
        _ws.requestPresentation();
        _ws.requestHistory();
        break;
      case 'presentation':
        _applyPresentation(data['data']);
        break;
      case 'history':
        _applyHistory(data);
        break;
      case 'chat':
        final String? clientId = data['client_message_id']?.toString();
        final user =
            clientId == null ? _pendingUser : _findLocalMessage(clientId);
        if (user != null && user == _pendingUser) {
          _stopWaiting();
          _pendingUser = null;
        }
        _acceptReply(data, user: user);
        break;
      case 'resumed_chat':
        final String? id = data['message_id']?.toString();
        final String? message = data['message']?.toString();
        final user = _findLocalMessage(data['client_message_id']?.toString());
        if (id != null &&
            message != null &&
            user == null &&
            !_messages.any((item) => item.id == id)) {
          _append(ChatMessage(id: id, role: ChatRole.user, text: message));
        }
        if (user != null && user == _pendingUser) {
          _stopWaiting();
          _pendingUser = null;
        }
        _acceptReply(data, user: user);
        break;
      case 'proactive':
        // 她主动开口（服务端心跳推送）：与普通回复同样展示、同样走表现与播报
        _acceptReply(data);
        break;
      case 'error':
        _stopWaiting();
        _pendingUser = null;
        _appendSystem('错误：${data['error'] ?? '未知错误'}');
        break;
      default:
        break;
    }
  }

  ChatMessage? _findLocalMessage(String? clientId) => clientId == null
      ? null
      : _messages
          .where((message) => message.clientMessageId == clientId)
          .firstOrNull;

  void _acceptReply(Map<String, dynamic> data, {ChatMessage? user}) {
    final String? messageId = data['message_id']?.toString();
    if (user != null && messageId != null) {
      user.id = messageId;
      setState(() => _messages.removeWhere(
            (message) => message != user && message.id == messageId,
          ));
    }
    final String reply = (data['reply'] ?? '').toString();
    if (data['queued'] == true) {
      _appendSystem(reply);
      return;
    }
    final String? id = data['reply_id']?.toString();
    if (id != null && _messages.any((message) => message.id == id)) {
      return;
    }
    _append(ChatMessage(
      id: id,
      role: ChatRole.assistant,
      text: reply.isEmpty ? '（空回复）' : reply,
      trustState: data['trust_state']?.toString(),
      model: data['model']?.toString(),
      fallback: data['fallback'] == true,
      notes: _stringList(data['notes']),
      sources: _sourceList(data['sources']),
    ));
    _applyPresentation(data['presentation']);
    _speakReply(reply);
    unawaited(_handleLinkOpenRequests(data['link_open_requests']));
  }

  Future<void> _handleLinkOpenRequests(dynamic value) async {
    if (value is! List || !mounted) {
      return;
    }
    int processed = 0;
    for (final dynamic item in value) {
      if (item is! Map<String, dynamic>) {
        continue;
      }
      final String requestId = item['request_id']?.toString() ?? '';
      final String url = item['url']?.toString() ?? '';
      if (requestId.length > 128 || url.isEmpty || url.length > 2048) {
        continue;
      }
      final String key = requestId.isEmpty ? url : requestId;
      if (_handledLinkOpenRequests.contains(key)) {
        continue;
      }
      if (!mounted) {
        return;
      }
      final bool accepted = await _linkOpenCoordinator.open(
        context,
        url,
        source: '你发送的链接',
        actor: LinkActor.elysia,
      );
      if (!accepted) {
        continue;
      }
      _handledLinkOpenRequests.add(key);
      processed++;
      if (processed >= 3) {
        break;
      }
    }
  }

  List<String> _stringList(dynamic value) {
    if (value is List) {
      return value.map((dynamic item) => item.toString()).toList();
    }
    return const <String>[];
  }

  List<Map<String, String>> _sourceList(dynamic value) {
    if (value is! List) {
      return const <Map<String, String>>[];
    }
    return value
        .whereType<Map>()
        .map(
          (Map item) => <String, String>{
            'title': (item['title'] ?? '').toString(),
            'url': (item['url'] ?? '').toString(),
          },
        )
        .where((Map<String, String> item) {
      final String url = item['url']!.toLowerCase();
      return url.startsWith('https://') || url.startsWith('http://');
    }).toList();
  }

  /// 把服务端补发的会话历史合并进消息列表。
  ///
  /// 重连后按服务端消息 ID 合并，保留尚未确认的本地输入。
  void _applyHistory(Map<String, dynamic> data) {
    final dynamic payload = data['data'];
    final dynamic items =
        payload is Map<String, dynamic> ? payload['items'] : null;
    if (items is! List || items.isEmpty) {
      return;
    }
    final Set<String> existingIds =
        _messages.map((message) => message.id).whereType<String>().toSet();
    final bool hasConversation =
        _messages.any((message) => message.role != ChatRole.system);
    final List<ChatMessage> restored = <ChatMessage>[];
    final String? pendingClientId = _pendingUser?.clientMessageId;
    bool restoredPendingAssistant = false;
    for (final dynamic item in items) {
      if (item is! Map<String, dynamic>) {
        continue;
      }
      final ChatRole role = switch (item['role']?.toString()) {
        'user' => ChatRole.user,
        'assistant' => ChatRole.assistant,
        _ => ChatRole.system,
      };
      final String text = (item['text'] ?? '').toString();
      final String? id = item['id']?.toString();
      final String? clientId = item['client_message_id']?.toString();
      if (text.isEmpty ||
          (id == null ? hasConversation : !existingIds.add(id))) {
        continue;
      }
      final local = role == ChatRole.user ? _findLocalMessage(clientId) : null;
      if (id != null && local != null) {
        local.id = id;
        continue;
      }
      restored.add(
        ChatMessage(
          id: id,
          role: role,
          text: text,
          time: DateTime.tryParse(item['ts']?.toString() ?? ''),
          trustState: item['trust_state']?.toString(),
          model: item['model']?.toString(),
          fallback: item['fallback'] == true,
          notes: _stringList(item['notes']),
          sources: _sourceList(item['sources']),
        ),
      );
      restoredPendingAssistant = restoredPendingAssistant ||
          (role == ChatRole.assistant &&
              pendingClientId != null &&
              clientId == pendingClientId);
    }
    if (restored.isEmpty || !mounted) {
      return;
    }
    setState(() {
      _messages.addAll(restored);
      if (!hasConversation) {
        _messages.add(
          ChatMessage(role: ChatRole.system, text: '已恢复上次会话记录'),
        );
      }
    });
    if (restoredPendingAssistant) {
      _stopWaiting();
      _pendingUser = null;
    }
    _scrollToBottom();
  }

  Future<void> _send() async {
    final String text = _input.text.trim();
    if (text.isEmpty || _waitingReply) {
      return;
    }
    _input.clear();
    // 打断上一段播报：用户已开始新一轮输入
    unawaited(_tts.stop());
    final String clientId =
        '${DateTime.now().microsecondsSinceEpoch}-${_random.nextInt(1 << 30)}';
    final user = ChatMessage(
      role: ChatRole.user,
      text: text,
      clientMessageId: clientId,
    );
    _append(user);
    _startWaiting();

    if (_ws.connected) {
      _pendingUser = user;
      _ws.sendChat(text, clientMessageId: clientId);
      return;
    }
    _pendingUser = user;
    try {
      final Map<String, dynamic> result =
          await _api.chat(text, clientMessageId: clientId);
      if (!mounted || !_messages.contains(user)) {
        return;
      }
      _stopWaiting();
      _pendingUser = null;
      _acceptReply(result, user: user);
    } on ApiException catch (error) {
      if (!mounted || !_messages.contains(user)) {
        return;
      }
      _stopWaiting();
      _pendingUser = null;
      _appendSystem(error.statusCode == 401
          ? '发送失败：鉴权未通过，请在「连接设置」中检查认证 token'
          : '发送失败：${error.message}');
    }
  }

  Future<void> _analyzeVideo() async {
    if (_waitingReply) {
      return;
    }
    final pathController = TextEditingController();
    final questionController = TextEditingController();
    final bool confirmed = await showDialog<bool>(
          context: context,
          builder: (BuildContext dialogContext) => AlertDialog(
            title: const Text('分析本地视频'),
            content: Column(
              mainAxisSize: MainAxisSize.min,
              children: <Widget>[
                const Text(
                  '目前支持 2 分钟以内、200 MiB 以内的视频。原视频只在 ELYSIA 服务所在设备上读取；\n'
                  '抽取的关键帧和语音会发送给 DeepSeek 分析，可能产生 API 用量。',
                ),
                const SizedBox(height: 12),
                TextField(
                  controller: pathController,
                  autofocus: true,
                  decoration: const InputDecoration(
                    labelText: '视频路径（ELYSIA 服务设备）',
                    hintText: r'C:\Videos\clip.mp4',
                  ),
                ),
                const SizedBox(height: 8),
                TextField(
                  controller: questionController,
                  decoration: const InputDecoration(
                    labelText: '想了解什么（可选）',
                    hintText: '例如：总结剧情、解释操作步骤',
                  ),
                ),
              ],
            ),
            actions: <Widget>[
              TextButton(
                onPressed: () => Navigator.pop(dialogContext, false),
                child: const Text('取消'),
              ),
              FilledButton(
                onPressed: () => Navigator.pop(dialogContext, true),
                child: const Text('分析并发送画面/语音'),
              ),
            ],
          ),
        ) ??
        false;
    final String path = pathController.text.trim();
    final String question = questionController.text.trim();
    pathController.dispose();
    questionController.dispose();
    if (!confirmed || path.isEmpty || !mounted) {
      return;
    }

    unawaited(_tts.stop());
    final user = ChatMessage(role: ChatRole.user, text: '分析视频：$path');
    _append(user);
    _startWaiting(timeout: const Duration(minutes: 6));
    try {
      final Map<String, dynamic> result =
          await _api.analyzeVideo(path, question: question);
      if (!mounted || !_messages.contains(user)) {
        return;
      }
      _stopWaiting();
      _acceptReply(result, user: user);
    } on ApiException catch (error) {
      if (!mounted || !_messages.contains(user)) {
        return;
      }
      _stopWaiting();
      _appendSystem('视频分析失败：${error.message}');
    }
  }

  void _startWaiting({Duration timeout = const Duration(seconds: 90)}) {
    setState(() => _waitingReply = true);
    _replyTimer?.cancel();
    _replyTimer = Timer(timeout, () {
      if (!mounted) {
        return;
      }
      _stopWaiting();
      _pendingUser = null;
      _appendSystem('等待回复超时，请检查主体服务是否在运行');
    });
  }

  void _stopWaiting() {
    _replyTimer?.cancel();
    _replyTimer = null;
    if (!mounted || !_waitingReply) {
      return;
    }
    setState(() => _waitingReply = false);
  }

  void _append(ChatMessage message) {
    if (!mounted) {
      return;
    }
    setState(() => _messages.add(message));
    _scrollToBottom();
  }

  void _appendSystem(String text) {
    // 重连时会重复收到同样的系统提示，连续相同系统行只显示一次
    final last = _messages.isNotEmpty ? _messages.last : null;
    if (last != null && last.role == ChatRole.system && last.text == text) {
      return;
    }
    _append(ChatMessage(role: ChatRole.system, text: text));
  }

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_scroll.hasClients) {
        return;
      }
      _scroll.animateTo(
        _scroll.position.maxScrollExtent,
        duration: const Duration(milliseconds: 220),
        curve: Curves.easeOut,
      );
    });
  }

  /// 记录后端下发的表现状态；解析失败时保留上一个有效值。
  void _applyPresentation(Object? json) {
    final PresentationState? next = PresentationState.tryParse(json);
    if (next == null || !mounted) {
      return;
    }
    setState(() => _presentation = next);
  }

  void _speakReply(String text) {
    if (!_voiceEnabled || !_tts.supported) {
      return;
    }
    final String content = text.trim();
    if (content.isEmpty) {
      return;
    }
    unawaited(_tts.speak(content).then((String? error) {
      if (error != null && mounted) {
        _appendSystem('语音播报未完成：$error');
      }
    }));
  }

  /// 本地交互的瞬时动作（思考中/说话中），优先于后端下发的动作。
  PresentationAction? get _localAction {
    if (_waitingReply) {
      return PresentationAction.thinking;
    }
    if (_tts.speaking) {
      return PresentationAction.speaking;
    }
    return null;
  }

  @override
  Widget build(BuildContext context) {
    return TweenAnimationBuilder<double>(
      // 入场动画：整屏淡入一次，窗口打开过渡更顺滑
      tween: Tween<double>(begin: 0, end: 1),
      duration: const Duration(milliseconds: 350),
      curve: Curves.easeOutCubic,
      builder: (BuildContext context, double value, Widget? child) =>
          Opacity(opacity: value, child: child),
      child: Scaffold(
        appBar: AppBar(
          title: const Text('爱莉希雅'),
          actions: <Widget>[
            if (_tts.supported)
              IconButton(
                tooltip: _voiceEnabled ? '关闭语音播报' : '开启语音播报',
                icon: Icon(
                  !_voiceEnabled
                      ? Icons.volume_off_outlined
                      : (_tts.speaking
                          ? Icons.volume_up
                          : Icons.record_voice_over_outlined),
                ),
                onPressed: () {
                  setState(() => _voiceEnabled = !_voiceEnabled);
                  if (!_voiceEnabled) {
                    unawaited(_tts.stop());
                  }
                },
              ),
            IconButton(
              tooltip: '主体状态',
              icon: const Icon(Icons.monitor_heart_outlined),
              onPressed: () {
                Navigator.of(context).push(
                  MaterialPageRoute<void>(
                    builder: (BuildContext context) => const StatusScreen(),
                  ),
                );
              },
            ),
            IconButton(
              tooltip: '连接设置',
              icon: const Icon(Icons.settings_outlined),
              onPressed: () async {
                final config = AppConfig.instance;
                final previousConnection = (
                  config.httpAuthority,
                  config.token,
                  config.useTls,
                );
                await Navigator.of(context).push(
                  MaterialPageRoute<void>(
                    builder: (BuildContext context) => const SettingsScreen(),
                  ),
                );
                if (!mounted) {
                  return;
                }
                if (previousConnection !=
                    (config.httpAuthority, config.token, config.useTls)) {
                  _stopWaiting();
                  _pendingUser = null;
                  setState(() => _messages.clear());
                }
                // 设置可能已变更，重建连接
                _ws.disconnect();
                _ws.connect();
              },
            ),
          ],
        ),
        body: _body(),
      ),
    );
  }

  /// 宽屏（Windows 窗口）左立绘右对话；窄屏保持单栏对话。
  Widget _body() {
    return LayoutBuilder(
      builder: (BuildContext context, BoxConstraints constraints) {
        if (constraints.maxWidth < 900) {
          return _conversation();
        }
        return Row(
          children: <Widget>[
            SizedBox(
              width: 380,
              child: Padding(
                padding: const EdgeInsets.fromLTRB(12, 12, 0, 12),
                child: PortraitStage(
                  presentation: _presentation,
                  action: _localAction,
                ),
              ),
            ),
            Expanded(child: _conversation()),
          ],
        );
      },
    );
  }

  Widget _conversation() {
    return Column(
      children: <Widget>[
        _connectionBar(),
        Expanded(
          child: _messages.isEmpty
              ? _emptyHint()
              : ListView.builder(
                  controller: _scroll,
                  padding: const EdgeInsets.fromLTRB(12, 12, 12, 8),
                  itemCount: _messages.length,
                  itemBuilder: (BuildContext context, int index) =>
                      _bubble(_messages[index]),
                ),
        ),
        _composer(),
      ],
    );
  }

  Widget _connectionBar() {
    String label;
    Color color;
    switch (_ws.state) {
      case WsState.connected:
        label = '实时通道已连接';
        color = const Color(0xFF69F0AE);
        break;
      case WsState.connecting:
        label = '正在连接实时通道…';
        color = const Color(0xFFFFD740);
        break;
      case WsState.disconnected:
        // 有具体错误时优先展示（如 token 无效），便于直接照着修
        label =
            _ws.lastError == null ? '未连接，将使用 HTTP 回退' : '未连接：${_ws.lastError}';
        color = const Color(0xFFFF5252);
        break;
    }
    return Container(
      width: double.infinity,
      color: _panelColor,
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
      child: Row(
        children: <Widget>[
          Container(
            width: 8,
            height: 8,
            decoration: BoxDecoration(color: color, shape: BoxShape.circle),
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Tooltip(
              message: label,
              child: Text(
                label,
                style: TextStyle(fontSize: 12, color: color),
                overflow: TextOverflow.ellipsis,
              ),
            ),
          ),
          if (_ws.state == WsState.disconnected)
            TextButton(
              onPressed: _ws.connect,
              child: const Text('重连'),
            ),
        ],
      ),
    );
  }

  Widget _emptyHint() {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(32),
        child: Text(
          '这里是你与爱莉希雅的对话。\n\n'
          '她只会在你允许的范围内行动，\n'
          '重要决定与记忆写入都会留下痕迹。',
          textAlign: TextAlign.center,
          style: TextStyle(
            height: 1.7,
            fontSize: 14,
            color: Colors.white.withValues(alpha: 0.55),
          ),
        ),
      ),
    );
  }

  Widget _bubble(ChatMessage message) {
    if (message.role == ChatRole.system) {
      return Padding(
        padding: const EdgeInsets.symmetric(vertical: 6),
        child: Center(
          child: Text(
            message.text,
            textAlign: TextAlign.center,
            style: TextStyle(
              fontSize: 12,
              color: Colors.white.withValues(alpha: 0.45),
            ),
          ),
        ),
      );
    }

    final bool isUser = message.role == ChatRole.user;
    final String meta = <String?>[
      message.trustState,
      message.model,
      if (message.fallback) '降级回复',
    ].whereType<String>().join(' · ');

    return Align(
      alignment: isUser ? Alignment.centerRight : Alignment.centerLeft,
      child: ConstrainedBox(
        constraints: BoxConstraints(
          maxWidth: MediaQuery.of(context).size.width * 0.78,
        ),
        child: Container(
          margin: const EdgeInsets.symmetric(vertical: 4),
          padding: const EdgeInsets.fromLTRB(14, 10, 14, 10),
          decoration: BoxDecoration(
            color: isUser ? _userColor : _assistantColor,
            borderRadius: BorderRadius.only(
              topLeft: const Radius.circular(16),
              topRight: const Radius.circular(16),
              bottomLeft: Radius.circular(isUser ? 16 : 4),
              bottomRight: Radius.circular(isUser ? 4 : 16),
            ),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            mainAxisSize: MainAxisSize.min,
            children: <Widget>[
              if (isUser)
                SelectableText(
                  message.text,
                  style: const TextStyle(fontSize: 14.5, height: 1.55),
                )
              else
                SelectableLinkText(
                  message.text,
                  style: const TextStyle(fontSize: 14.5, height: 1.55),
                  onLinkTap: (BuildContext _, String url) async {
                    await _linkOpenCoordinator.open(
                      context,
                      url,
                      source: message.model ?? '爱莉希雅回复',
                    );
                  },
                ),
              if (!isUser && message.sources.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 8),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: <Widget>[
                      Text(
                        '参考来源',
                        style: TextStyle(
                          fontSize: 11,
                          color: Colors.white.withValues(alpha: 0.5),
                        ),
                      ),
                      for (final Map<String, String> source in message.sources)
                        SelectableLinkText(
                          '${source['title']}\n${source['url']}',
                          style: TextStyle(
                            fontSize: 11,
                            height: 1.35,
                            color:
                                Colors.lightBlueAccent.withValues(alpha: 0.9),
                          ),
                          onLinkTap: (BuildContext _, String url) async {
                            await _linkOpenCoordinator.open(
                              context,
                              url,
                              source: source['title'] ?? '参考来源',
                            );
                          },
                        ),
                    ],
                  ),
                ),
              if (!isUser && meta.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 6),
                  child: Text(
                    meta,
                    style: TextStyle(
                      fontSize: 11,
                      color: Colors.white.withValues(alpha: 0.4),
                    ),
                  ),
                ),
              if (!isUser && message.notes.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 6),
                  child: Text(
                    message.notes.join('\n'),
                    style: TextStyle(
                      fontSize: 11,
                      height: 1.4,
                      color: Colors.white.withValues(alpha: 0.35),
                    ),
                  ),
                ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _composer() {
    return Container(
      color: _panelColor,
      padding: const EdgeInsets.fromLTRB(12, 8, 12, 12),
      child: SafeArea(
        top: false,
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.end,
          children: <Widget>[
            Expanded(
              child: TextField(
                controller: _input,
                minLines: 1,
                maxLines: 5,
                textInputAction: TextInputAction.send,
                onSubmitted: (String _) => _send(),
                decoration: InputDecoration(
                  hintText: '和爱莉希雅说点什么…',
                  filled: true,
                  fillColor: _inputColor,
                  contentPadding: const EdgeInsets.symmetric(
                    horizontal: 16,
                    vertical: 12,
                  ),
                  border: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(16),
                    borderSide: BorderSide.none,
                  ),
                ),
              ),
            ),
            const SizedBox(width: 8),
            IconButton(
              tooltip: '让爱莉希雅看一眼（前置摄像头）',
              onPressed: _waitingReply ? null : _lookAround,
              icon: const Icon(Icons.photo_camera_outlined),
            ),
            IconButton(
              tooltip: _visionWatching ? '停止持续观察' : '开启持续观察（看窗外）',
              onPressed: _toggleVisionWatch,
              icon: Icon(
                _visionWatching ? Icons.visibility : Icons.visibility_outlined,
                color: _visionWatching ? Colors.redAccent : null,
              ),
            ),
            IconButton(
              tooltip: '分析本地视频',
              onPressed: _waitingReply ? null : _analyzeVideo,
              icon: const Icon(Icons.movie_outlined),
            ),
            const SizedBox(width: 4),
            IconButton.filled(
              key: const ValueKey('chat-send-button'),
              onPressed: _waitingReply ? null : _send,
              icon: _waitingReply
                  ? const SizedBox(
                      width: 18,
                      height: 18,
                      child: CircularProgressIndicator(strokeWidth: 2),
                    )
                  : const Icon(Icons.send),
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _lookAround() async {
    if (_waitingReply) return;
    final question = _input.text.trim();
    if (question.isNotEmpty) {
      _input.clear();
    }
    unawaited(_tts.stop());
    final user = ChatMessage(
      role: ChatRole.user,
      text: question.isEmpty ? '（让爱莉希雅看一眼外面）' : '看看外面：$question',
    );
    _append(user);
    _startWaiting(timeout: const Duration(minutes: 3));
    try {
      final resp = await _api.visionSnapshot(question: question);
      if (!mounted || !_messages.contains(user)) return;
      _stopWaiting();
      _acceptReply(resp, user: user);
    } on ApiException catch (error) {
      if (!mounted || !_messages.contains(user)) return;
      _stopWaiting();
      _appendSystem('摄像头观察失败：${error.message}');
    } catch (e) {
      if (!mounted || !_messages.contains(user)) return;
      _stopWaiting();
      _appendSystem('摄像头观察失败：$e');
    }
  }

  Future<void> _toggleVisionWatch() async {
    if (_togglingVisionWatch) return;
    _togglingVisionWatch = true;
    final int gen = ++_watchGeneration;
    try {
      if (_visionWatching) {
        _watchTimer?.cancel();
        _watchTimer = null;
        await _api.visionWatchStop();
        if (!mounted || gen != _watchGeneration) return;
        setState(() => _visionWatching = false);
      } else {
        final status = await _api.visionWatchStart();
        if (!mounted || gen != _watchGeneration) return;
        final running = status['running'] == true;
        setState(() => _visionWatching = running);
        _watchTimer?.cancel();
        _watchTimer = running
            ? Timer.periodic(const Duration(seconds: 4), (_) => _pollVisionWatch())
            : null;
      }
    } catch (e) {
      if (!mounted) return;
      _appendSystem('持续观察切换失败：$e');
    } finally {
      _togglingVisionWatch = false;
    }
  }

  Future<void> _pollVisionWatch() async {
    if (!mounted || !_visionWatching) return;
    final int gen = _watchGeneration;
    try {
      final status = await _api.visionWatchStatus();
      final running = status['running'] == true;
      if (!mounted || gen != _watchGeneration) return;
      setState(() => _visionWatching = running);
      if (!running) {
        _watchTimer?.cancel();
        _watchTimer = null;
      }
    } catch (_) {}
  }
}
