"""持续观察模式状态机：低帧率采样、dHash 变化检测、冷却节流与超时自动释放。"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from config.settings import Settings
from vision.camera_capture import (
    CameraCaptureError,
    CameraProvider,
    OpenCVCameraProvider,
    _frame_to_rgb,
    encode_jpeg_bytes,
)
from vision.change_detector import ChangeDetector

logger = logging.getLogger(__name__)


class WatchSessionManager:
    """管理持续「看窗外」会话，确保单槽位最新帧、超时自动关闭与硬件安全释放。"""

    def __init__(
        self,
        settings: Settings,
        *,
        on_observation: Callable[[bytes], None] | None = None,
        can_continue: Callable[[], bool] | None = None,
        provider: CameraProvider | None = None,
    ) -> None:
        self.settings = settings
        self.on_observation = on_observation
        self.can_continue = can_continue
        self.provider = provider or OpenCVCameraProvider()

        self._lock = threading.Lock()
        self._running = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._obs_lock = threading.Lock()
        self._obs_busy = False
        self._camera_index = settings.vision_camera_index
        self._started_at = 0.0
        self._expires_at = 0.0
        self._last_trigger_at = 0.0
        self._last_preview_jpeg: bytes | None = None
        self._last_error: str | None = None
        self._frames_sampled = 0
        self._triggers_fired = 0
        self._detector = ChangeDetector(
            dhash_threshold=settings.vision_watch_dhash_threshold,
            mse_threshold=settings.vision_watch_mse_threshold,
        )

    def start(
        self,
        *,
        camera_index: int | None = None,
        max_minutes: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return self._status_locked()
            if self._thread is not None and self._thread.is_alive():
                return self._status_locked()
            idx = self.settings.vision_camera_index if camera_index is None else camera_index
            minutes = max(1, max_minutes or self.settings.vision_watch_max_minutes)
            now_ts = time.time()
            self._camera_index = idx
            self._started_at = now_ts
            self._expires_at = now_ts + minutes * 60
            self._last_trigger_at = 0.0
            self._last_preview_jpeg = None
            self._last_error = None
            self._frames_sampled = 0
            self._triggers_fired = 0
            self._detector.reset()
            self._stop_event.clear()
            self._running = True
            self._thread = threading.Thread(
                target=self._run_loop, name="elysia-vision-watch", daemon=True
            )
            self._thread.start()
            return self._status_locked()

    def stop(self, reason: str = "user_requested") -> dict[str, Any]:
        thread: threading.Thread | None = None
        with self._lock:
            if not self._running:
                return self._status_locked()
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        with self._lock:
            self._running = False
            if thread is None or not thread.is_alive():
                self._thread = None
            self._last_preview_jpeg = None
            if reason != "user_requested":
                self._last_error = reason
            return self._status_locked()

    def latest_preview_jpeg(self) -> bytes | None:
        with self._lock:
            return self._last_preview_jpeg if self._running else None

    def _status_locked(self) -> dict[str, Any]:
        now_ts = time.time()
        remaining = max(0, int(self._expires_at - now_ts)) if self._running else 0
        return {
            "running": self._running,
            "camera_index": self._camera_index,
            "backend": self.settings.vision_backend,
            "started_at": self._started_at if self._running else None,
            "remaining_seconds": remaining,
            "frames_sampled": self._frames_sampled,
            "triggers_fired": self._triggers_fired,
            "last_error": self._last_error,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def _run_loop(self) -> None:
        cap = None
        try:
            cap = self.provider.open(self._camera_index)
            # 预热丢弃前几帧
            for _ in range(max(1, self.settings.vision_warmup_frames)):
                if self._stop_event.is_set():
                    return
                cap.read()

            interval = max(1.0, float(self.settings.vision_watch_interval_seconds))
            cooldown = max(5.0, float(self.settings.vision_watch_cooldown_seconds))

            while not self._stop_event.is_set():
                now_ts = time.time()
                if now_ts >= self._expires_at:
                    logger.info("持续观察模式已达到最大时长，自动关闭。")
                    break
                if self.can_continue is not None and not self.can_continue():
                    logger.info("主体进入睡眠或安全模式，自动停止持续观察。")
                    break

                ok, frame = cap.read()
                if ok and frame is not None:
                    rgb = _frame_to_rgb(frame)
                    jpeg_bytes, _, _ = encode_jpeg_bytes(
                        rgb,
                        max_side=self.settings.vision_max_side,
                        quality=self.settings.vision_jpeg_quality,
                    )
                    with self._lock:
                        self._last_preview_jpeg = jpeg_bytes
                        self._frames_sampled += 1

                    change = self._detector.evaluate(jpeg_bytes)
                    if change.changed and (now_ts - self._last_trigger_at) >= cooldown:
                        self._last_trigger_at = now_ts
                        with self._lock:
                            self._triggers_fired += 1
                        if self.on_observation is not None:
                            self._dispatch_observation(jpeg_bytes)

                self._stop_event.wait(interval)
        except CameraCaptureError as exc:
            with self._lock:
                self._last_error = str(exc)
            logger.warning("持续观察摄像头异常: %s", exc)
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            logger.exception("持续观察线程异常: %s", exc)
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            with self._lock:
                if self._thread is threading.current_thread():
                    self._running = False
                    self._thread = None
                    self._last_preview_jpeg = None

    def _dispatch_observation(self, jpeg_bytes: bytes) -> None:
        with self._obs_lock:
            if self._obs_busy:
                return
            self._obs_busy = True

        def _worker() -> None:
            try:
                if self.on_observation is not None and not self._stop_event.is_set():
                    self.on_observation(jpeg_bytes)
            except Exception as exc:
                logger.warning("持续观察回调异常: %s", exc)
            finally:
                with self._obs_lock:
                    self._obs_busy = False

        threading.Thread(target=_worker, name="elysia-vision-obs", daemon=True).start()
