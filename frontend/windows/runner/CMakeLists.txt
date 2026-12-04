cmake_minimum_required(VERSION 3.14)
project(runner LANGUAGES CXX)

# Define the application target. To change its name, change BINARY_NAME in the
# top-level CMakeLists.txt, not the value here, or `flutter run` will no longer
# work.
#
# Any new source files that you add to the application should be added here.
add_executable(${BINARY_NAME} WIN32
  "flutter_window.cpp"
  "main.cpp"
  "utils.cpp"
  "win32_window.cpp"
  "${FLUTTER_MANAGED_DIR}/generated_plugin_registrant.cc"
  "Runner.rc"
  "runner.exe.manifest"
)

# Apply the standard set of build settings. This can be removed for applications
# that need different build settings.
apply_standard_settings(${BINARY_NAME})

# Add preprocessor definitions for the build version.
target_compile_definitions(${BINARY_NAME} PRIVATE "FLUTTER_VERSION=\"${FLUTTER_VERSION}\"")
target_compile_definitions(${BINARY_NAME} PRIVATE "FLUTTER_VERSION_MAJOR=${FLUTTER_VERSION_MAJOR}")
target_compile_definitions(${BINARY_NAME} PRIVATE "FLUTTER_VERSION_MINOR=${FLUTTER_VERSION_MINOR}")
target_compile_definitions(${BINARY_NAME} PRIVATE "FLUTTER_VERSION_PATCH=${FLUTTER_VERSION_PATCH}")
target_compile_definitions(${BINARY_NAME} PRIVATE "FLUTTER_VERSION_BUILD=${FLUTTER_VERSION_BUILD}")

# Disable Windows macros that collide with C++ standard library functions.
target_compile_definitions(${BINARY_NAME} PRIVATE "NOMINMAX")

# Add dependency libraries and include directories. Add any application-specific
# dependencies here.
target_link_libraries(${BINARY_NAME} PRIVATE flutter flutter_wrapper_app)
target_link_libraries(${BINARY_NAME} PRIVATE "dwmapi.lib")
target_include_directories(${BINARY_NAME} PRIVATE "${CMAKE_SOURCE_DIR}")

# Run the Flutter tool portions of the build. This must not be removed.
add_dependencies(${BINARY_NAME} flutter_assemble)

# === Live2D Cubism SDK for Native（原生桥接，方案 B）===
# SDK 需手动下载解压到 windows/third_party/，不入版本库（见 .gitignore）。
# 未安装 SDK 时自动跳过，静态立绘不受影响。
set(LIVE2D_SDK_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../third_party/CubismSdkForNative-5-r.5")
set(LIVE2D_CORE_PATH "${LIVE2D_SDK_ROOT}/Core")
set(LIVE2D_FRAMEWORK_PATH "${LIVE2D_SDK_ROOT}/Framework")
if(EXISTS "${LIVE2D_CORE_PATH}/include/Live2DCubismCore.h")
  message(STATUS "Live2D Cubism SDK found: ${LIVE2D_SDK_ROOT}")

  # Cubism Core 静态库（MD 运行时，与 Flutter runner 一致；VS2022 = 143）
  add_library(Live2DCubismCore STATIC IMPORTED)
  set(LIVE2D_CORE_LIB "${LIVE2D_CORE_PATH}/lib/windows/x86_64/143")
  set_target_properties(Live2DCubismCore PROPERTIES
    IMPORTED_LOCATION_DEBUG "${LIVE2D_CORE_LIB}/Live2DCubismCore_MDd.lib"
    IMPORTED_LOCATION_RELEASE "${LIVE2D_CORE_LIB}/Live2DCubismCore_MD.lib"
    IMPORTED_LOCATION_PROFILE "${LIVE2D_CORE_LIB}/Live2DCubismCore_MD.lib"
    INTERFACE_INCLUDE_DIRECTORIES "${LIVE2D_CORE_PATH}/include"
  )

  # Cubism Framework（D3D11 渲染后端）
  set(FRAMEWORK_SOURCE D3D11)
  add_subdirectory("${LIVE2D_FRAMEWORK_PATH}" "${CMAKE_CURRENT_BINARY_DIR}/Framework")
  target_link_libraries(Framework PUBLIC Live2DCubismCore d3d11.lib d3dcompiler.lib)

  target_sources(${BINARY_NAME} PRIVATE "live2d_plugin.cpp" "live2d_plugin.h")
  target_compile_definitions(${BINARY_NAME} PRIVATE ELYSIA_LIVE2D_AVAILABLE=1)
  # 源文件含中文注释/字符串：统一按 UTF-8 解析，禁用 CRT 安全函数警告（/WX 下会报错）
  target_compile_options(${BINARY_NAME} PRIVATE /utf-8)
  target_compile_definitions(${BINARY_NAME} PRIVATE _CRT_SECURE_NO_WARNINGS)
  target_include_directories(${BINARY_NAME} PRIVATE
    "${LIVE2D_CORE_PATH}/include"
    "${LIVE2D_FRAMEWORK_PATH}/src"
  )
  target_link_libraries(${BINARY_NAME} PRIVATE
    Framework d3d11.lib d3dcompiler.lib dxguid.lib windowscodecs.lib
    # PluginRegistrar / TextureRegistrarImpl 位于 wrapper_plugin 库
    flutter_wrapper_plugin
  )

  # Framework 着色器（.fx）拷贝到 exe 目录，运行时按相对路径加载
  add_custom_command(TARGET ${BINARY_NAME} POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_directory
      "${LIVE2D_FRAMEWORK_PATH}/src/Rendering/D3D11/Shaders"
      "$<TARGET_FILE_DIR:${BINARY_NAME}>/FrameworkShaders"
  )
else()
  message(STATUS "Live2D Cubism SDK not found; building without Live2D support")
endif()
