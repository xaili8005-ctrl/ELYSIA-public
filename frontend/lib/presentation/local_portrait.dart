import 'package:material_ui/material_ui.dart';

import 'local_portrait_stub.dart'
    if (dart.library.io) 'local_portrait_io.dart' as impl;

/// 读取本地立绘文件（Windows/原生）；不可用或路径无效时返回 null。
Widget? localPortrait(String path) => impl.localPortrait(path);
