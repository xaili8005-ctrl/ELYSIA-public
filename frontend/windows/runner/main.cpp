#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>
#include <windows.h>
#include <string>
#include <vector>

#include "flutter_window.h"
#include "utils.h"

namespace {

constexpr wchar_t kSingleInstanceMutex[] = L"ElysiaFrontendSingleInstance.";
constexpr wchar_t kShowWindowMessage[] = L"ElysiaFrontendShowWindow.";
constexpr wchar_t kWindowTitle[] = L"elysia_frontend";

struct ElysiaWindow {
  HWND hwnd;
  DWORD pid;
  bool visible;
};

bool ProcessMatchesImage(HANDLE process, const std::wstring& self_image) {
  wchar_t image[MAX_PATH] = {};
  DWORD size = MAX_PATH;
  return ::QueryFullProcessImageName(process, 0, image, &size) &&
         ::_wcsicmp(image, self_image.c_str()) == 0;
}

bool IsSameExecutable(DWORD pid, const std::wstring& self_image) {
  if (pid == 0 || pid == ::GetCurrentProcessId()) return false;
  HANDLE process =
      ::OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
  if (process == nullptr) return false;
  bool matches = ProcessMatchesImage(process, self_image);
  ::CloseHandle(process);
  return matches;
}

struct FindWindowData {
  std::wstring self_image;
  std::vector<ElysiaWindow> windows;
};

BOOL CALLBACK FindElysiaWindowProc(HWND hwnd, LPARAM lparam) {
  auto* data = reinterpret_cast<FindWindowData*>(lparam);
  wchar_t title[64] = {};
  if (::GetWindowText(hwnd, title, 64) == 0 ||
      ::wcscmp(title, kWindowTitle) != 0) {
    return TRUE;
  }
  DWORD pid = 0;
  ::GetWindowThreadProcessId(hwnd, &pid);
  if (!IsSameExecutable(pid, data->self_image)) return TRUE;
  data->windows.push_back({hwnd, pid, ::IsWindowVisible(hwnd) != FALSE});
  return TRUE;
}

std::vector<ElysiaWindow> FindElysiaWindows(const std::wstring& self_image) {
  FindWindowData data{self_image, {}};
  ::EnumWindows(FindElysiaWindowProc, reinterpret_cast<LPARAM>(&data));
  return data.windows;
}

bool WindowResponds(HWND hwnd) {
  DWORD_PTR result = 0;
  return ::SendMessageTimeout(hwnd, WM_NULL, 0, 0, SMTO_ABORTIFHUNG, 1000,
                              &result) != 0;
}

HWND FindHealthyVisibleWindow(const std::vector<ElysiaWindow>& windows) {
  for (const auto& window : windows) {
    if (window.visible && ::IsWindow(window.hwnd) && WindowResponds(window.hwnd)) {
      return window.hwnd;
    }
  }
  return nullptr;
}

void WakeElysiaWindows(const std::wstring& self_image, UINT message) {
  for (const auto& window : FindElysiaWindows(self_image)) {
    if (::IsWindow(window.hwnd)) {
      ::PostMessage(window.hwnd, message, 0, 0);
    }
  }
}

bool TerminateVerifiedHungWindows(const std::wstring& self_image) {
  bool terminated = false;
  for (const auto& window : FindElysiaWindows(self_image)) {
    // Hidden instances can hold the mutex too, so recover them when unresponsive.
    if (!::IsWindow(window.hwnd) || WindowResponds(window.hwnd)) {
      continue;
    }
    ::Sleep(250);
    if (!::IsWindow(window.hwnd) || WindowResponds(window.hwnd) ||
        !::IsHungAppWindow(window.hwnd)) {
      continue;
    }
    HANDLE process = ::OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE, FALSE, window.pid);
    if (process == nullptr) continue;
    if (ProcessMatchesImage(process, self_image) &&
        ::WaitForSingleObject(process, 0) != WAIT_OBJECT_0 &&
        ::TerminateProcess(process, 1)) {
      terminated = true;
    }
    ::CloseHandle(process);
  }
  return terminated;
}

}  // namespace

int APIENTRY wWinMain(_In_ HINSTANCE instance, _In_opt_ HINSTANCE prev,
                      _In_ wchar_t *command_line, _In_ int show_command) {
  // Attach to console when present (e.g., 'flutter run') or create a
  // new console when running with a debugger.
  if (!::AttachConsole(ATTACH_PARENT_PROCESS) && ::IsDebuggerPresent()) {
    CreateAndAttachConsole();
  }

  const std::wstring self_image = GetExecutablePath();
  if (self_image.empty()) {
    return EXIT_FAILURE;
  }
  const std::wstring mutex_name =
      GetExecutableScopedName(kSingleInstanceMutex, self_image);
  const UINT show_message = ::RegisterWindowMessage(
      GetExecutableScopedName(kShowWindowMessage, self_image).c_str());
  if (show_message == 0) {
    return EXIT_FAILURE;
  }

  HANDLE single_instance_mutex =
      ::CreateMutex(nullptr, TRUE, mutex_name.c_str());
  if (single_instance_mutex == nullptr) {
    return EXIT_FAILURE;
  }
  if (::GetLastError() == ERROR_ALREADY_EXISTS) {
    ::CloseHandle(single_instance_mutex);
    single_instance_mutex = nullptr;
    ::PostMessage(HWND_BROADCAST, show_message, 0, 0);
    HWND holder = nullptr;
    bool recovered_hung = false;
    for (int i = 0; i < 600; ++i) {
      const auto windows = FindElysiaWindows(self_image);
      for (const auto& window : windows) {
        if (window.visible && ::IsWindow(window.hwnd)) {
          holder = window.hwnd;
          break;
        }
      }
      if (holder != nullptr) break;
      if (i % 20 == 0) {
        WakeElysiaWindows(self_image, show_message);
      }
      if (i >= 100 && i % 20 == 0) {
        if (TerminateVerifiedHungWindows(self_image)) {
          recovered_hung = true;
          break;
        }
      }
      ::Sleep(50);
    }
    if (holder != nullptr && WindowResponds(holder)) {
      return EXIT_SUCCESS;
    }
    const auto windows = FindElysiaWindows(self_image);
    if (FindHealthyVisibleWindow(windows) != nullptr) {
      return EXIT_SUCCESS;
    }
    if (!recovered_hung && !TerminateVerifiedHungWindows(self_image)) {
      return EXIT_SUCCESS;
    }
    for (int i = 0; i < 60; ++i) {
      single_instance_mutex =
          ::CreateMutex(nullptr, TRUE, mutex_name.c_str());
      if (single_instance_mutex != nullptr &&
          ::GetLastError() != ERROR_ALREADY_EXISTS) {
        break;
      }
      if (single_instance_mutex != nullptr) {
        ::CloseHandle(single_instance_mutex);
      }
      single_instance_mutex = nullptr;
      ::Sleep(50);
    }
    if (single_instance_mutex == nullptr) {
      return EXIT_FAILURE;
    }
  }

  // --hidden 参数：静默启动（进程与 WS 在后台运行，窗口不显示）
  const wchar_t *raw_command_line = ::GetCommandLineW();
  const bool start_hidden =
      raw_command_line != nullptr &&
      ::wcsstr(raw_command_line, L"--hidden") != nullptr;

  // Initialize COM, so that it is available for use in the library and/or
  // plugins.
  ::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

  flutter::DartProject project(L"data");

  std::vector<std::string> command_line_arguments =
      GetCommandLineArguments();

  project.set_dart_entrypoint_arguments(std::move(command_line_arguments));

  FlutterWindow window(project);
  window.SetStartHidden(start_hidden);
  Win32Window::Point origin(10, 10);
  Win32Window::Size size(1280, 720);
  if (!window.Create(L"elysia_frontend", origin, size)) {
    return EXIT_FAILURE;
  }
  window.SetQuitOnClose(true);

  ::MSG msg;
  while (::GetMessage(&msg, nullptr, 0, 0)) {
    ::TranslateMessage(&msg);
    ::DispatchMessage(&msg);
  }

  ::CoUninitialize();
  return EXIT_SUCCESS;
}
