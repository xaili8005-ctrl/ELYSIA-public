import 'package:material_ui/material_ui.dart';

import 'config/app_config.dart';
import 'screens/group_review_screen.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await AppConfig.instance.load();
  runApp(const GroupReviewApp());
}

class GroupReviewApp extends StatelessWidget {
  const GroupReviewApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: '群学习审阅',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(
          seedColor: const Color(0xFF80CBC4),
          brightness: Brightness.dark,
        ),
        useMaterial3: true,
      ),
      home: const GroupReviewScreen(),
    );
  }
}
