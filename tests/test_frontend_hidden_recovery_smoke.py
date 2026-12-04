from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
RELEASE_DIR = ROOT / "frontend" / "build" / "windows" / "x64" / "runner" / "Release"
EXE_NAME = "elysia_frontend.exe"
WINDOW_TITLE = "elysia_frontend"
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SUSPEND_RESUME = 0x0800

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
EnumWindowsProc = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
)

user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindowTextW.argtypes = [
    wintypes.HWND,
    wintypes.LPWSTR,
    ctypes.c_int,
]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.DWORD),
]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsHungAppWindow.argtypes = [wintypes.HWND]
user32.IsHungAppWindow.restype = wintypes.BOOL
user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_size_t),
]
user32.SendMessageTimeoutW.restype = wintypes.LPARAM
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
ntdll.NtSuspendProcess.restype = wintypes.LONG
ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
ntdll.NtResumeProcess.restype = wintypes.LONG


def _process_image(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not kernel32.QueryFullProcessImageNameW(
            handle, 0, buffer, ctypes.byref(size)
        ):
            return ""
        return buffer.value
    finally:
        kernel32.CloseHandle(handle)


def _find_windows(exe: Path, *, visible: bool | None = None) -> list[tuple[int, int]]:
    expected = os.path.normcase(str(exe.resolve()))
    found: list[tuple[int, int]] = []

    @EnumWindowsProc
    def visit(hwnd: int, _: int) -> bool:
        title = ctypes.create_unicode_buffer(64)
        if user32.GetWindowTextW(hwnd, title, len(title)) == 0:
            return True
        if title.value != WINDOW_TITLE:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value or os.path.normcase(_process_image(pid.value)) != expected:
            return True
        is_visible = bool(user32.IsWindowVisible(hwnd))
        if visible is None or is_visible == visible:
            found.append((hwnd, pid.value))
        return True

    user32.EnumWindows(visit, 0)
    return found


def _wait_for_window(
    exe: Path,
    *,
    visible: bool,
    timeout: float,
    exclude_pid: int = 0,
) -> tuple[int, int] | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for hwnd, pid in _find_windows(exe, visible=visible):
            if pid != exclude_pid:
                return hwnd, pid
        time.sleep(0.1)
    return None


def _responds(hwnd: int) -> bool:
    result = ctypes.c_size_t()
    return bool(
        user32.SendMessageTimeoutW(
            hwnd,
            0,
            0,
            0,
            0x0002,
            1000,
            ctypes.byref(result),
        )
    )


def _wait_for_responsive(hwnd: int, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _responds(hwnd):
            return True
        time.sleep(0.1)
    return False


def _copy_or_link(source: str, destination: str) -> str:
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)
    return destination


def _suspend_process(process: subprocess.Popen) -> int:
    handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, process.pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return int(ntdll.NtSuspendProcess(handle))
    finally:
        kernel32.CloseHandle(handle)


def _resume_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, process.pid)
    if handle:
        try:
            ntdll.NtResumeProcess(handle)
        finally:
            kernel32.CloseHandle(handle)


def _stop_process(process: subprocess.Popen | None, *, resume: bool = False) -> None:
    if process is None:
        return
    if resume:
        _resume_process(process)
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@unittest.skipUnless(
    os.name == "nt"
    and (
        os.environ.get("ELYSIA_FRONTEND_RECOVERY_SMOKE") == "1"
        or any("test_frontend_hidden_recovery_smoke" in arg for arg in sys.argv)
    ),
    "explicit Windows frontend recovery smoke test",
)
class FrontendHiddenRecoverySmokeTests(unittest.TestCase):
    def isolated_app(self):
        if not (RELEASE_DIR / EXE_NAME).exists():
            self.skipTest("Release frontend is not built")
        temp = tempfile.TemporaryDirectory(prefix="elysia-frontend-recovery-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        app_dir = root / "app"
        shutil.copytree(RELEASE_DIR, app_dir, copy_function=_copy_or_link)
        appdata = root / "appdata"
        localappdata = root / "localappdata"
        appdata.mkdir()
        localappdata.mkdir()
        env = os.environ.copy()
        env["APPDATA"] = str(appdata)
        env["LOCALAPPDATA"] = str(localappdata)
        return app_dir / EXE_NAME, app_dir, env

    def test_hung_hidden_instance_is_replaced(self) -> None:
        if not (RELEASE_DIR / EXE_NAME).exists():
            self.skipTest("Release frontend is not built")

        with tempfile.TemporaryDirectory(prefix="elysia-frontend-recovery-") as temp:
            root = Path(temp)
            app_dir = root / "app"
            shutil.copytree(RELEASE_DIR, app_dir, copy_function=_copy_or_link)
            exe = app_dir / EXE_NAME
            appdata = root / "appdata"
            localappdata = root / "localappdata"
            appdata.mkdir()
            localappdata.mkdir()
            env = os.environ.copy()
            env["APPDATA"] = str(appdata)
            env["LOCALAPPDATA"] = str(localappdata)

            hidden = subprocess.Popen(
                [str(exe), "--hidden"],
                cwd=app_dir,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            replacement: subprocess.Popen[bytes] | None = None
            try:
                hidden_window = _wait_for_window(exe, visible=False, timeout=20)
                self.assertIsNotNone(hidden_window)

                handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, hidden.pid)
                self.assertTrue(handle)
                try:
                    self.assertEqual(ntdll.NtSuspendProcess(handle), 0)
                finally:
                    kernel32.CloseHandle(handle)

                replacement = subprocess.Popen(
                    [str(exe)],
                    cwd=app_dir,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                visible_window = _wait_for_window(
                    exe,
                    visible=True,
                    timeout=45,
                    exclude_pid=hidden.pid,
                )
                self.assertIsNotNone(visible_window)
                self.assertNotEqual(visible_window[1], hidden.pid)
                self.assertTrue(_responds(visible_window[0]))
                hidden.wait(timeout=5)
                self.assertIsNotNone(hidden.returncode)
            finally:
                for process in (replacement, hidden):
                    if process is None or process.poll() is not None:
                        continue
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def test_healthy_visible_instance_is_woken_without_termination(self):
        exe, app_dir, env = self.isolated_app()
        original = subprocess.Popen([str(exe)], cwd=app_dir, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        replacement = None
        try:
            window = _wait_for_window(exe, visible=True, timeout=20)
            self.assertIsNotNone(window)
            self.assertEqual(window[1], original.pid)
            self.assertTrue(_wait_for_responsive(window[0]))
            replacement = subprocess.Popen([str(exe)], cwd=app_dir, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertEqual(replacement.wait(timeout=10), 0)
            self.assertIsNone(original.poll())
            self.assertTrue(_wait_for_responsive(window[0]))
        finally:
            _stop_process(replacement)
            _stop_process(original)

    def test_healthy_hidden_instance_is_woken_without_termination(self):
        exe, app_dir, env = self.isolated_app()
        hidden = subprocess.Popen([str(exe), "--hidden"], cwd=app_dir, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        replacement = None
        try:
            hidden_window = _wait_for_window(exe, visible=False, timeout=20)
            self.assertIsNotNone(hidden_window)
            self.assertEqual(hidden_window[1], hidden.pid)
            replacement = subprocess.Popen([str(exe)], cwd=app_dir, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            visible_window = _wait_for_window(exe, visible=True, timeout=20)
            self.assertIsNotNone(visible_window)
            self.assertEqual(visible_window[1], hidden.pid)
            self.assertTrue(_wait_for_responsive(visible_window[0]))
            self.assertEqual(replacement.wait(timeout=10), 0)
            self.assertIsNone(hidden.poll())
        finally:
            _stop_process(replacement)
            _stop_process(hidden)

    def test_different_image_with_same_title_is_not_terminated(self):
        exe, app_dir, env = self.isolated_app()
        other_exe = app_dir / "elysia_frontend_other.exe"
        shutil.copy2(exe, other_exe)
        hidden = subprocess.Popen([str(exe), "--hidden"], cwd=app_dir, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        other = None
        replacement = None
        try:
            self.assertIsNotNone(_wait_for_window(exe, visible=False, timeout=20))
            other = subprocess.Popen([str(other_exe)], cwd=app_dir, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            other_window = _wait_for_window(other_exe, visible=True, timeout=20)
            self.assertIsNotNone(other_window)
            self.assertTrue(_wait_for_responsive(other_window[0]))
            replacement = subprocess.Popen([str(exe)], cwd=app_dir, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            visible_window = _wait_for_window(exe, visible=True, timeout=20)
            self.assertIsNotNone(visible_window)
            self.assertEqual(visible_window[1], hidden.pid)
            self.assertTrue(_wait_for_responsive(visible_window[0]))
            self.assertEqual(replacement.wait(timeout=10), 0)
            self.assertIsNone(other.poll())
            self.assertTrue(_wait_for_responsive(other_window[0]))
        finally:
            _stop_process(replacement)
            _stop_process(hidden)
            _stop_process(other)

    def test_visible_hung_holder_is_recovered(self):
        exe, app_dir, env = self.isolated_app()
        original = subprocess.Popen([str(exe)], cwd=app_dir, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        replacement = None
        try:
            window = _wait_for_window(exe, visible=True, timeout=20)
            self.assertIsNotNone(window)
            self.assertTrue(_wait_for_responsive(window[0]))
            self.assertEqual(_suspend_process(original), 0)
            self.assertFalse(_responds(window[0]))
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not user32.IsHungAppWindow(window[0]):
                time.sleep(0.1)
            if not user32.IsHungAppWindow(window[0]):
                self.skipTest(
                    "Windows session did not mark the manually suspended visible window "
                    f"as hung within 10 seconds (pid={original.pid}, hwnd={window[0]}, "
                    "SendMessageTimeout=false, IsHungAppWindow=0)"
                )
            replacement = subprocess.Popen([str(exe)], cwd=app_dir, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            visible_window = _wait_for_window(
                exe, visible=True, timeout=45, exclude_pid=original.pid,
            )
            self.assertIsNotNone(visible_window)
            self.assertNotEqual(visible_window[1], original.pid)
            self.assertTrue(_wait_for_responsive(visible_window[0]))
            original.wait(timeout=5)
            self.assertIsNotNone(original.returncode)
        finally:
            _stop_process(replacement)
            _stop_process(original, resume=True)


if __name__ == "__main__":
    unittest.main()
