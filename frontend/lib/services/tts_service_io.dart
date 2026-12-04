import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'tts_service_interface.dart';

/// 原生平台本地语音合成。
///
/// Windows：调用系统 SAPI（System.Speech）离线播报，中文音色取系统已装的
/// 女声；文本先写临时文件再由脚本读取，避免中文与引号在命令行转义出错。
/// 其他原生平台（如 Android）暂未接入本地引擎，如实返回不可用。
class TtsService extends TtsEngine {
  Process? _process;
  String? _tempFile;
  bool _speaking = false;
  bool _disposed = false;

  @override
  bool get supported => Platform.isWindows;

  @override
  bool get speaking => _speaking;

  @override
  Future<String?> speak(String text) async {
    final String content = text.trim();
    if (content.isEmpty) {
      return null;
    }
    if (!supported) {
      return '当前平台未启用本地语音播报';
    }
    // 新回复先打断上一段，避免两段声音叠在一起
    await stop();
    File? file;
    try {
      file = File(
        '${Directory.systemTemp.path}${Platform.pathSeparator}'
        'elysia_tts_${DateTime.now().microsecondsSinceEpoch}.txt',
      );
      await file.writeAsString(content, encoding: utf8);
      _tempFile = file.path;
      final Process process = await Process.start(
        'powershell',
        <String>[
          '-NoProfile',
          '-NonInteractive',
          '-EncodedCommand',
          base64Encode(_utf16le(_script(file.path))),
        ],
      );
      _process = process;
      _setSpeaking(true);
      final int code = await process.exitCode;
      final bool current = identical(_process, process);
      if (current) {
        _process = null;
        _setSpeaking(false);
      }
      if (code != 0 && current) {
        return '系统语音合成进程异常退出（代码 $code）';
      }
      return null;
    } catch (error) {
      _process = null;
      _setSpeaking(false);
      return '语音播报失败：$error';
    } finally {
      // 只清理自己创建的临时文件，避免误删下一段播报的文本
      if (file != null) {
        if (_tempFile == file.path) {
          _tempFile = null;
        }
        await _deleteFile(file.path);
      }
    }
  }

  @override
  Future<void> stop() async {
    final Process? process = _process;
    _process = null;
    _setSpeaking(false);
    // 语音由 PowerShell 进程内的 SAPI 合成，结束进程即停止发声
    process?.kill();
    final String? path = _tempFile;
    _tempFile = null;
    if (path != null) {
      await _deleteFile(path);
    }
  }

  String _script(String path) {
    final String escaped = path.replaceAll("'", "''");
    return '''
Add-Type -AssemblyName System.Speech
\$text = [IO.File]::ReadAllText('$escaped', [Text.Encoding]::UTF8)
\$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
\$synth.Rate = 0
\$synth.Volume = 100
try { \$synth.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Female) } catch { }
\$synth.Speak(\$text)
\$synth.Dispose()
''';
  }

  /// -EncodedCommand 需要 UTF-16LE 字节的 Base64。
  Uint8List _utf16le(String source) {
    final Uint8List bytes = Uint8List(source.length * 2);
    for (int index = 0; index < source.length; index++) {
      final int unit = source.codeUnitAt(index);
      bytes[index * 2] = unit & 0xFF;
      bytes[index * 2 + 1] = (unit >> 8) & 0xFF;
    }
    return bytes;
  }

  Future<void> _deleteFile(String path) async {
    try {
      await File(path).delete();
    } catch (_) {
      // 临时文件清理失败不影响播报结果
    }
  }

  void _setSpeaking(bool value) {
    if (_disposed || _speaking == value) {
      return;
    }
    _speaking = value;
    notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    _process?.kill();
    _process = null;
    super.dispose();
  }
}
