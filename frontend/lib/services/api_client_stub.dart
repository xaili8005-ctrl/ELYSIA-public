import '../config/app_config.dart';
import 'api_client_interface.dart';

/// 兜底实现：平台既非 io 也非 html 时的占位。
class ApiClient extends ApiClientBase {
  ApiClient({AppConfig? config}) : super(config);

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}
