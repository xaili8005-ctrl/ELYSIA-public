// Live2D 原生桥接插件（方案 B，阶段 L1：原生渲染 MVP）。
//
// 职责：MethodChannel 接收 Dart 指令，D3D11 离屏渲染 Cubism 模型到
// DXGI 共享纹理，注册为 Flutter 外部纹理（GpuSurfaceTexture）。
// 未安装 SDK 时整个文件不参与编译（见 runner/CMakeLists.txt）。
#ifndef ELYSIA_RUNNER_LIVE2D_PLUGIN_H_
#define ELYSIA_RUNNER_LIVE2D_PLUGIN_H_

#include <flutter/flutter_engine.h>
#include <flutter/method_channel.h>
#include <flutter/plugin_registrar_windows.h>
#include <flutter/standard_method_codec.h>
#include <flutter/texture_registrar.h>

#include <memory>

namespace elysia {

class Live2DPlugin {
 public:
  // 在 FlutterWindow::OnCreate 中调用，挂到引擎的 messenger 与纹理注册器。
  static void RegisterWithEngine(flutter::FlutterEngine* engine);

  // 在 FlutterWindow::OnDestroy（引擎销毁前）调用：停掉全部渲染线程并
  // 释放实例，防止退出时渲染线程访问已销毁引擎导致僵死进程。
  static void ShutdownAll();

 private:
  explicit Live2DPlugin(flutter::FlutterEngine* engine);
  ~Live2DPlugin();

  void HandleMethodCall(
      const flutter::MethodCall<flutter::EncodableValue>& call,
      std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>> result);

  flutter::FlutterEngine* engine_;
  std::unique_ptr<flutter::PluginRegistrarWindows> pluginRegistrar_;
  std::unique_ptr<flutter::MethodChannel<flutter::EncodableValue>> channel_;

  // 前向声明，实现细节收敛在 .cpp。
  struct State;
  std::unique_ptr<State> state_;
};

}  // namespace elysia

#endif  // ELYSIA_RUNNER_LIVE2D_PLUGIN_H_
