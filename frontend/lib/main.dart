import 'package:material_ui/material_ui.dart';

import 'config/app_config.dart';
import 'screens/chat_screen.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  // 启动时恢复持久化的连接配置（host/port/token）
  await AppConfig.instance.load();
  runApp(const ElysiaApp());
}

class ElysiaApp extends StatelessWidget {
  const ElysiaApp({super.key});

  @override
  Widget build(BuildContext context) {
    final ColorScheme scheme = ColorScheme.fromSeed(
      seedColor: const Color(0xFFB39DDB),
      brightness: Brightness.dark,
    );
    return MaterialApp(
      title: '爱莉希雅',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: scheme,
        useMaterial3: true,
        scaffoldBackgroundColor: const Color(0xFF121016),
        appBarTheme: const AppBarTheme(
          backgroundColor: Color(0xFF17141D),
          centerTitle: false,
        ),
      ),
      home: const ChatScreen(),
    );
  }
}
