import 'dart:io';

import 'package:material_ui/material_ui.dart';

/// 从本地磁盘读取立绘（png/jpg/webp）。
///
/// 路径为空、文件不存在或不是图片时返回 null，由调用方回退到内置素材/占位。
Widget? localPortrait(String path) {
  final String trimmed = path.trim();
  if (trimmed.isEmpty) {
    return null;
  }
  final File file = File(trimmed);
  if (!file.existsSync()) {
    return null;
  }
  return Image.file(
    file,
    fit: BoxFit.contain,
    errorBuilder: (BuildContext context, Object error, StackTrace? stack) =>
        Tooltip(
      message: '立绘加载失败：$error',
      child: Icon(
        Icons.broken_image_outlined,
        size: 36,
        color: Colors.white.withValues(alpha: 0.35),
      ),
    ),
  );
}
