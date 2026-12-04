import 'dart:async';
import 'dart:collection';
import 'dart:math';

import 'package:flutter/foundation.dart';
import 'package:flutter/gestures.dart';
import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import 'link_web_window.dart';

const String linkRuleVersion = '1.2.0';

final RegExp _urlPattern = RegExp(
  r'''https?://[^\s<>"']+''',
  caseSensitive: false,
);
final RegExp _controlCharacters = RegExp(r'[\x00-\x20\x7f]');
final RegExp _encodedControlCharacters = RegExp(
  r'%(?:0[0-9a-f]|1[0-9a-f]|7f)',
  caseSensitive: false,
);
final RegExp _ipv4Pattern = RegExp(r'^\d{1,3}(?:\.\d{1,3}){3}$');

const Set<String> _shortLinkHosts = <String>{
  'bit.ly',
  'buff.ly',
  'cutt.ly',
  'goo.gl',
  'is.gd',
  'ow.ly',
  'rebrand.ly',
  'shorturl.at',
  't.co',
  'tinyurl.com',
};

const Set<String> _localHostSuffixes = <String>{
  '.localhost',
  '.localtest.me',
  '.local',
  '.localdomain',
  '.internal',
  '.intranet',
  '.lan',
  '.corp',
  '.home.arpa',
  '.test',
  '.invalid',
};

const Set<String> _sensitiveUrlWords = <String>{
  'account',
  'auth',
  'checkout',
  'login',
  'password',
  'payment',
  'private-key',
  'security',
  'seed',
  'signin',
  'verify',
  'wallet',
};

enum LinkRisk { low, medium, high }

enum LinkActor { user, elysia }

class LinkReview {
  const LinkReview({
    required this.uri,
    required this.normalizedUrl,
    required this.risk,
    required this.reasons,
    required this.blocked,
  });

  final Uri? uri;
  final String normalizedUrl;
  final LinkRisk risk;
  final List<String> reasons;
  final bool blocked;
}

class LinkSecurityPolicy {
  static LinkReview review(String rawUrl) {
    final List<String> reasons = <String>[];
    Uri? uri;

    if (rawUrl.isEmpty) {
      reasons.add('链接为空');
    } else if (rawUrl.length > 2048) {
      reasons.add('链接超过 2048 个字符');
    }
    if (_controlCharacters.hasMatch(rawUrl)) {
      reasons.add('链接包含空白或控制字符');
    }
    if (rawUrl.contains(r'\')) {
      reasons.add('链接包含浏览器解析歧义字符');
    }
    if (_encodedControlCharacters.hasMatch(rawUrl)) {
      reasons.add('链接包含编码后的控制字符');
    }

    try {
      uri = Uri.tryParse(rawUrl);
    } on FormatException {
      uri = null;
    }
    if (uri == null) {
      reasons.add('链接不是合法的 URI');
    } else {
      final String scheme = uri.scheme.toLowerCase();
      if (scheme != 'http' && scheme != 'https') {
        reasons.add('只允许 HTTP 或 HTTPS 链接');
      }
      if (!uri.hasAuthority || uri.host.isEmpty) {
        reasons.add('链接缺少有效主机');
      }
      if (uri.userInfo.isNotEmpty) {
        reasons.add('链接包含账号或密码信息');
      }
      if (uri.host.contains('%')) {
        reasons.add('主机包含编码歧义');
      }

      try {
        if (uri.port < 1 || uri.port > 65535) {
          reasons.add('链接端口无效');
        }
      } on FormatException {
        reasons.add('链接端口无效');
      }

      final String rawHost = uri.host.toLowerCase();
      final String host = _normalizeHost(rawHost);
      if (_isIpLiteral(host)) {
        reasons.add('不允许直接打开 IP 地址链接');
      }
      if (host == 'localhost' ||
          host == 'localhost.localdomain' ||
          host == 'localtest.me' ||
          _localHostSuffixes.any(host.endsWith)) {
        reasons.add('不允许直接打开本机或局域网主机链接');
      }
      if (!RegExp(r'^[\x21-\x7e]+$').hasMatch(host) || !_isValidHost(host)) {
        reasons.add('主机包含编码歧义或格式无效');
      }
    }

    if (reasons.isNotEmpty) {
      return LinkReview(
        uri: uri,
        normalizedUrl: uri?.toString() ?? rawUrl,
        risk: LinkRisk.high,
        reasons: reasons,
        blocked: true,
      );
    }

    final Uri target = uri!;
    final String host = _normalizeHost(target.host.toLowerCase());
    final String scheme = target.scheme.toLowerCase();
    if (scheme == 'http') {
      reasons.add('链接使用明文 HTTP，传输内容可能被窃听或篡改');
    }
    if (_shortLinkHosts.contains(host)) {
      reasons.add('这是短链接，无法在打开前确认最终目标');
    }
    if (host.split('.').any((String label) => label.startsWith('xn--'))) {
      reasons.add('域名包含 Punycode 编码，可能存在同形异义字符');
    }
    if (target.hasPort && target.port != (scheme == 'https' ? 443 : 80)) {
      reasons.add('链接使用了非标准端口');
    }
    if (host.split('.').length > 4) {
      reasons.add('域名包含异常多的子域名');
    }
    final String targetText = '$host${target.path}'.toLowerCase();
    if (_sensitiveUrlWords.any(targetText.contains)) {
      reasons.add('链接路径或域名涉及登录、支付、钱包等敏感操作');
    }

    return LinkReview(
      uri: target,
      normalizedUrl: target.toString(),
      risk: reasons.isEmpty ? LinkRisk.low : LinkRisk.medium,
      reasons: reasons,
      blocked: false,
    );
  }

  static String _normalizeHost(String host) {
    return host.endsWith('.') ? host.substring(0, host.length - 1) : host;
  }

  static bool _isIpLiteral(String host) {
    if (host.contains(':') || _ipv4Pattern.hasMatch(host)) {
      return true;
    }
    final List<String> labels = host.split('.');
    return labels.every(_isNumericHostPart) ||
        (labels.isNotEmpty && _isNumericHostPart(labels.last));
  }

  static bool _isNumericHostPart(String label) {
    return RegExp(r'^(?:0[xX][0-9a-fA-F]{1,8}|[0-9]{1,10})$').hasMatch(label);
  }

  static bool _isValidHost(String host) {
    if (host.isEmpty || host.length > 253) {
      return false;
    }
    final RegExp labelPattern = RegExp(
      r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$',
    );
    return host.split('.').every(labelPattern.hasMatch);
  }
}

typedef LinkAuditWriter = Future<Map<String, dynamic>> Function(
    Map<String, dynamic> payload);
typedef LinkLauncher = Future<void> Function(Uri uri, [String? webWindowName]);
typedef LinkWebWindowReserver = Future<bool> Function(String windowName);
typedef LinkWebWindowCloser = Future<void> Function(String windowName);
typedef LinkTapHandler = Future<void> Function(
  BuildContext context,
  String url,
);

class SelectableLinkText extends StatefulWidget {
  const SelectableLinkText(
    this.text, {
    super.key,
    this.style,
    required this.onLinkTap,
  });

  final String text;
  final TextStyle? style;
  final LinkTapHandler onLinkTap;

  @override
  State<SelectableLinkText> createState() => _SelectableLinkTextState();
}

class _SelectableLinkTextState extends State<SelectableLinkText> {
  final List<TapGestureRecognizer> _recognizers = <TapGestureRecognizer>[];
  late TextSpan _spans;

  @override
  void initState() {
    super.initState();
    _rebuildSpans();
  }

  @override
  void didUpdateWidget(SelectableLinkText oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.text != widget.text ||
        oldWidget.style != widget.style ||
        oldWidget.onLinkTap != widget.onLinkTap) {
      _rebuildSpans();
    }
  }

  void _rebuildSpans() {
    for (final TapGestureRecognizer recognizer in _recognizers) {
      recognizer.dispose();
    }
    _recognizers.clear();

    final List<TextSpan> spans = <TextSpan>[];
    final TextStyle linkStyle = (widget.style ?? const TextStyle()).copyWith(
      color: Colors.lightBlueAccent,
      decoration: TextDecoration.underline,
      decorationColor: Colors.lightBlueAccent,
    );
    int offset = 0;
    for (final RegExpMatch match in _urlPattern.allMatches(widget.text)) {
      if (match.start > offset) {
        spans.add(TextSpan(text: widget.text.substring(offset, match.start)));
      }
      final String url = _trimUrlMatch(widget.text, match.start, match.end);
      final TapGestureRecognizer recognizer = TapGestureRecognizer()
        ..onTap = () {
          unawaited(widget.onLinkTap(context, url));
        };
      _recognizers.add(recognizer);
      spans.add(TextSpan(
        text: url,
        style: linkStyle,
        recognizer: recognizer,
      ));
      offset = match.start + url.length;
    }
    if (offset < widget.text.length) {
      spans.add(TextSpan(text: widget.text.substring(offset)));
    }
    _spans = TextSpan(children: spans);
  }

  @override
  void dispose() {
    for (final TapGestureRecognizer recognizer in _recognizers) {
      recognizer.dispose();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return SelectableText.rich(_spans, style: widget.style);
  }
}

class _LinkOpenRequest {
  const _LinkOpenRequest({
    required this.context,
    required this.rawUrl,
    required this.source,
    required this.actor,
  });

  final BuildContext context;
  final String rawUrl;
  final String? source;
  final LinkActor actor;
}

class LinkOpenCoordinator {
  LinkOpenCoordinator({
    required LinkAuditWriter audit,
    required LinkLauncher launch,
    bool? isWeb,
    LinkWebWindowReserver? reserveWebWindow,
    LinkWebWindowCloser? closeWebWindow,
    void Function()? onClosed,
  })  : _audit = audit,
        _launch = launch,
        _isWeb = isWeb ?? kIsWeb,
        _reserveWebWindow = reserveWebWindow ?? _reserveBrowserWindow,
        _closeWebWindow = closeWebWindow ?? closeLinkWebWindow,
        _onClosed = onClosed;

  static const int maxQueuedRequests = 4;

  final LinkAuditWriter _audit;
  final LinkLauncher _launch;
  final bool _isWeb;
  final LinkWebWindowReserver _reserveWebWindow;
  final LinkWebWindowCloser _closeWebWindow;
  final void Function()? _onClosed;
  final Random _random = Random.secure();
  final Queue<_LinkOpenRequest> _queue = Queue<_LinkOpenRequest>();
  bool _draining = false;
  bool _closed = false;
  Future<void> _drainFuture = Future<void>.value();
  Future<void>? _closeFuture;

  /// 仅表示请求已进入队列；真正的确认、审计与打开由队列依次处理。
  Future<bool> open(
    BuildContext context,
    String rawUrl, {
    String? source,
    LinkActor actor = LinkActor.user,
  }) async {
    if (_closed || !context.mounted || _queue.length >= maxQueuedRequests) {
      return false;
    }
    _queue.add(_LinkOpenRequest(
      context: context,
      rawUrl: rawUrl,
      source: source,
      actor: actor,
    ));
    _startDrain();
    return true;
  }

  void _startDrain() {
    if (_draining) {
      return;
    }
    _draining = true;
    _drainFuture = _drainQueue();
  }

  Future<void> _drainQueue() async {
    try {
      while (_queue.isNotEmpty) {
        final _LinkOpenRequest request = _queue.removeFirst();
        if (!request.context.mounted) {
          continue;
        }
        try {
          await _process(request);
        } catch (_) {
          // 单个请求失败不能阻断后续排队请求；confirmed pending 由服务端保留。
        }
      }
    } finally {
      _draining = false;
    }
  }

  /// 停止接收新请求，并等待已受理请求写完审计后再关闭审计客户端。
  Future<void> close() {
    return _closeFuture ??= () async {
      _closed = true;
      _queue.clear();
      await _drainFuture;
      _onClosed?.call();
    }();
  }

  Future<void> _process(_LinkOpenRequest request) async {
    final BuildContext context = request.context;
    final LinkReview review = LinkSecurityPolicy.review(request.rawUrl);
    if (review.blocked) {
      if (context.mounted) {
        await _showBlocked(context, review);
      }
      final bool recorded = await _recordDecision(
        review,
        request: request,
        decision: 'blocked',
      );
      if (!recorded && context.mounted) {
        _showAuditFailure(context, 'not_opened');
      }
      return;
    }

    final String proposalId = _newProposalId();
    final String windowName = 'elysia-link-$proposalId';
    Future<bool>? reservedWindow;
    final bool? confirmed = await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (BuildContext dialogContext) => _LinkConfirmationDialog(
        review: review,
        displayUrl: _displayUrl(review),
        source: request.source,
        actor: request.actor,
        onConfirm: () {
          if (_isWeb) {
            // 必须在确认按钮的用户手势内先占住命名窗口，异步审计后再导航。
            reservedWindow = _reserveWebWindow(windowName).catchError(
              (Object _) => false,
            );
          }
        },
      ),
    );
    if (confirmed != true) {
      if (!context.mounted) {
        return;
      }
      final bool recorded = await _recordDecision(
        review,
        request: request,
        decision: 'cancelled',
      );
      if (!recorded && context.mounted) {
        _showAuditFailure(context, 'not_opened');
      }
      return;
    }

    bool navigated = false;
    try {
      final LinkReview rechecked = LinkSecurityPolicy.review(request.rawUrl);
      if (rechecked.blocked ||
          rechecked.normalizedUrl != review.normalizedUrl) {
        if (context.mounted) {
          await _showBlocked(context, rechecked);
        }
        await _recordDecision(
          rechecked,
          request: request,
          decision: 'blocked',
        );
        return;
      }

      final Map<String, dynamic> audit = await _audit(_decisionPayload(
        rechecked,
        request: request,
        decision: 'confirmed',
        requestId: proposalId,
      ));
      final Object? issuedId = audit['proposal_id'];
      final Object? issuedToken = audit['proposal_token'];
      if (issuedId is! String || issuedToken is! String) {
        throw StateError('服务端未签发链接提案');
      }
      if (!context.mounted) {
        await _recordResult(issuedId, issuedToken, 'unverified');
        return;
      }

      try {
        final Future<bool>? reservation = reservedWindow;
        if (reservation != null && !await reservation) {
          throw StateError('浏览器未能保留打开链接的窗口');
        }
        await _launch(rechecked.uri!, _isWeb ? windowName : null);
        navigated = true;
      } catch (_) {
        if (context.mounted) {
          _showMessage(context, '链接打开失败，请检查系统浏览器设置');
        }
        final bool recorded =
            await _recordResult(issuedId, issuedToken, 'failed');
        if (!recorded && context.mounted) {
          _showAuditFailure(context, 'failed');
        }
        return;
      }

      final String result = _isWeb ? 'unverified' : 'opened';
      final bool recorded =
          await _recordResult(issuedId, issuedToken, result);
      if (!recorded && context.mounted) {
        _showAuditFailure(context, result);
      }
    } catch (_) {
      if (context.mounted) {
        _showMessage(context, '安全审查未写入审计，链接未打开');
      }
      return;
    } finally {
      if (_isWeb && !navigated) {
        try {
          if (reservedWindow != null) await reservedWindow;
        } catch (_) {}
        try {
          await _closeWebWindow(windowName);
        } catch (_) {}
      }
    }
  }

  Future<void> _showBlocked(BuildContext context, LinkReview review) {
    return showDialog<void>(
      context: context,
      builder: (BuildContext dialogContext) => AlertDialog(
        title: const Text('链接已阻止'),
        scrollable: true,
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: review.reasons
              .map((String reason) => Padding(
                    padding: const EdgeInsets.only(bottom: 6),
                    child: Text('• $reason'),
                  ))
              .toList(),
        ),
        actions: <Widget>[
          TextButton(
            onPressed: () => Navigator.pop(dialogContext),
            child: const Text('知道了'),
          ),
        ],
      ),
    );
  }

  Future<bool> _recordDecision(
    LinkReview review, {
    required _LinkOpenRequest request,
    required String decision,
  }) async {
    try {
      await _audit(_decisionPayload(
        review,
        request: request,
        decision: decision,
      ));
      return true;
    } catch (_) {
      return false;
    }
  }

  Future<bool> _recordResult(
      String proposalId, String proposalToken, String result) async {
    try {
      await _audit(<String, dynamic>{
        'proposal_id': proposalId,
        'proposal_token': proposalToken,
        'decision': 'confirmed',
        'result': result,
        'stage': 'result',
      });
      return true;
    } catch (_) {
      return false;
    }
  }

  Map<String, dynamic> _decisionPayload(
    LinkReview review, {
    required _LinkOpenRequest request,
    required String decision,
    String? requestId,
  }) {
    return <String, dynamic>{
      'url': review.normalizedUrl,
      'actor': request.actor.name,
      'decision': decision,
      'result': decision == 'confirmed' ? 'pending' : 'not_opened',
      'stage': 'decision',
      'rule_version': linkRuleVersion,
      if (requestId != null) 'request_id': requestId,
      if (request.source != null && request.source!.isNotEmpty)
        'source': request.source,
    };
  }

  String _newProposalId() {
    final StringBuffer hex = StringBuffer('lop_');
    for (int index = 0; index < 16; index++) {
      hex.write(_random.nextInt(256).toRadixString(16).padLeft(2, '0'));
    }
    return hex.toString();
  }

  void _showAuditFailure(BuildContext context, String result) {
    if (!context.mounted) {
      return;
    }
    _showMessage(
      context,
      result == 'opened'
          ? '链接已打开，但打开结果未写入审计'
          : result == 'unverified'
              ? '浏览器打开结果无法核实，且未写入审计'
              : '本次审查未写入审计',
    );
  }

  String _displayUrl(LinkReview review) {
    final Uri? uri = review.uri;
    if (uri == null) {
      return review.normalizedUrl;
    }
    final Uri baseUri = Uri(
      scheme: uri.scheme,
      host: uri.host,
      port: uri.hasPort ? uri.port : null,
      path: uri.path,
    );
    return '${baseUri.toString()}'
        '${uri.hasQuery ? '?[查询参数已隐藏]' : ''}'
        '${uri.hasFragment ? '#[片段已隐藏]' : ''}';
  }

  void _showMessage(BuildContext context, String message) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(content: Text(message)),
    );
  }
}

class _LinkConfirmationDialog extends StatefulWidget {
  const _LinkConfirmationDialog({
    required this.review,
    required this.displayUrl,
    required this.source,
    required this.actor,
    required this.onConfirm,
  });

  final LinkReview review;
  final String displayUrl;
  final String? source;
  final LinkActor actor;
  final VoidCallback onConfirm;

  @override
  State<_LinkConfirmationDialog> createState() =>
      _LinkConfirmationDialogState();
}

class _LinkConfirmationDialogState extends State<_LinkConfirmationDialog> {
  Timer? _enableTimer;
  bool _canConfirm = false;
  bool _confirmed = false;
  bool _submitting = false;

  @override
  void initState() {
    super.initState();
    _enableTimer = Timer(const Duration(milliseconds: 600), () {
      if (mounted) {
        setState(() => _canConfirm = true);
      }
    });
  }

  @override
  void dispose() {
    _enableTimer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AlertDialog(
      title: Text(
        widget.actor == LinkActor.elysia ? '爱莉希雅请求打开链接' : '打开链接前检查',
      ),
      scrollable: true,
      content: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: <Widget>[
          if (widget.source != null && widget.source!.isNotEmpty) ...<Widget>[
            Text('来源：${widget.source}'),
            const SizedBox(height: 8),
          ],
          if (widget.actor == LinkActor.elysia) ...<Widget>[
            const Text('爱莉希雅收到你发送的链接，想在确认后打开。'),
            const SizedBox(height: 8),
          ],
          Text('目标主机：${widget.review.uri?.host ?? '未知'}'),
          const SizedBox(height: 8),
          SelectableText(widget.displayUrl),
          const SizedBox(height: 12),
          if (widget.review.reasons.isEmpty)
            const Text('未命中本地风险规则，但这不代表页面内容已经过验证。')
          else
            ...widget.review.reasons.map(
              (String reason) => Padding(
                padding: const EdgeInsets.only(bottom: 4),
                child: Text('• $reason'),
              ),
            ),
          CheckboxListTile(
            value: _confirmed,
            onChanged: (bool? value) {
              setState(() => _confirmed = value == true);
            },
            title: const Text('我确认要打开这个链接'),
            controlAffinity: ListTileControlAffinity.leading,
            contentPadding: EdgeInsets.zero,
          ),
        ],
      ),
      actions: <Widget>[
        TextButton(
          onPressed: () => Navigator.pop(context, false),
          child: const Text('取消'),
        ),
        FilledButton(
          onPressed: _canConfirm && _confirmed && !_submitting
              ? () {
                  if (_submitting) return;
                  setState(() => _submitting = true);
                  widget.onConfirm();
                  Navigator.pop(context, true);
                }
              : null,
          child: const Text('仍要打开'),
        ),
      ],
    );
  }
}

Future<bool> _reserveBrowserWindow(String windowName) {
  return launchUrl(
    Uri.parse('about:blank'),
    mode: LaunchMode.platformDefault,
    webOnlyWindowName: windowName,
  );
}

Future<void> launchLinkExternally(Uri uri, [String? webWindowName]) async {
  final bool launched = await launchUrl(
    uri,
    mode: kIsWeb ? LaunchMode.platformDefault : LaunchMode.externalApplication,
    webOnlyWindowName: kIsWeb ? webWindowName : null,
  );
  if (!launched) {
    throw StateError('系统浏览器未能打开链接');
  }
}

String _trimUrlMatch(String text, int start, int end) {
  const Set<String> punctuation = <String>{
    '.',
    ',',
    '!',
    '?',
    ';',
    ':',
    '。',
    '，',
    '！',
    '？',
    '；',
    '：',
    '、',
  };
  const Map<String, String> closingPairs = <String, String>{
    ')': '(',
    ']': '[',
    '}': '{',
    '）': '（',
    '】': '【',
    '》': '《',
    '」': '「',
    '』': '『',
  };

  while (end > start) {
    final String character = text[end - 1];
    if (punctuation.contains(character)) {
      end--;
      continue;
    }
    final String? opener = closingPairs[character];
    if (opener != null) {
      final String candidate = text.substring(start, end);
      final int closings = candidate.split(character).length - 1;
      final int openings = candidate.split(opener).length - 1;
      if (closings > openings) {
        end--;
        continue;
      }
    }
    break;
  }
  return text.substring(start, end);
}
