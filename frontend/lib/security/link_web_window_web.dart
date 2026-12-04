// ignore_for_file: deprecated_member_use, avoid_web_libraries_in_flutter
import 'dart:html' as html;

Future<void> closeLinkWebWindow(String windowName) async {
  html.window.open('', windowName).close();
}
