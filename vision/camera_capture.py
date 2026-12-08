"""本地摄像头枚举、预热抓拍与图像标准化。

Windows 下优先使用 cv2.CAP_DSHOW 避免 MSMF 黑帧与释放卡顿；
按需抓拍模式在取帧后立即释放硬件，保证摄像头指示灯及时熄灭。
"""
from __future__ import annotations

import io
import os
from dataclasses import dataclass
from typing import Any, Protocol

from PIL import Image


class CameraCaptureError(RuntimeError):
    """摄像头不可用、打开失败或抓拍失败。"""


@dataclass(frozen=True, slots=True)
class CameraDevice:
    index: int
    name: str
    backend: str


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    jpeg_bytes: bytes
    width: int
    height: int
    camera_index: int


class CameraHandle(Protocol):
    def isOpened(self) -> bool: ...
    def read(self) -> tuple[bool, Any]: ...
    def release(self) -> None: ...


class CameraProvider(Protocol):
    def open(self, index: int) -> CameraHandle: ...
    def list_devices(self, max_probe: int = 4) -> list[CameraDevice]: ...


def encode_jpeg_bytes(
    rgb_or_image: Any,
    *,
    max_side: int = 768,
    quality: int = 78,
) -> tuple[bytes, int, int]:
    """将 RGB 数组或 PIL Image 等比缩放、剥离元数据并编码为内存 JPEG。"""
    if isinstance(rgb_or_image, Image.Image):
        img = rgb_or_image.convert("RGB")
    else:
        img = Image.fromarray(rgb_or_image).convert("RGB")
    if max_side > 0:
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=max(30, min(95, quality)))
    return buf.getvalue(), img.width, img.height


class OpenCVCameraProvider:
    """基于 opencv-python-headless 的本地摄像头提供器。"""

    def __init__(self) -> None:
        self._cv2: Any | None = None

    def _import_cv2(self) -> Any:
        if self._cv2 is None:
            try:
                import cv2  # type: ignore
            except ImportError as exc:
                raise CameraCaptureError(
                    "缺少 opencv-python-headless，请运行 python -m pip install -r requirements.txt。"
                ) from exc
            self._cv2 = cv2
        return self._cv2

    def open(self, index: int) -> CameraHandle:
        cv2 = self._import_cv2()
        backends = [cv2.CAP_DSHOW, cv2.CAP_ANY] if os.name == "nt" else [cv2.CAP_ANY]
        for backend in backends:
            cap = cv2.VideoCapture(index, backend)
            if cap is not None and cap.isOpened():
                return cap
            if cap is not None:
                cap.release()
        raise CameraCaptureError(f"无法打开摄像头 #{index}，请检查是否被其他程序占用或已禁用。")

    def list_devices(self, max_probe: int = 4) -> list[CameraDevice]:
        cv2 = self._import_cv2()
        devices: list[CameraDevice] = []
        backend_label = "dshow" if os.name == "nt" else "default"
        backend = cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY
        for idx in range(max_probe):
            cap = cv2.VideoCapture(idx, backend)
            try:
                if cap is not None and cap.isOpened():
                    devices.append(
                        CameraDevice(index=idx, name=f"Camera #{idx}", backend=backend_label)
                    )
            finally:
                if cap is not None:
                    cap.release()
        return devices


def _frame_to_rgb(frame: Any) -> Any:
    """将 OpenCV BGR 帧转换为 RGB；若已是 RGB/PIL 则直接返回。"""
    if isinstance(frame, Image.Image):
        return frame
    try:
        import cv2  # type: ignore
        if hasattr(frame, "ndim") and frame.ndim == 3 and frame.shape[2] == 3:
            return cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    except Exception:
        pass
    return frame


def capture_snapshot(
    camera_index: int = 0,
    *,
    warmup_frames: int = 8,
    max_side: int = 768,
    quality: int = 78,
    provider: CameraProvider | None = None,
) -> CapturedFrame:
    """打开摄像头、预热去黑帧、抓拍 1 帧后立即释放硬件。"""
    cam_provider = provider or OpenCVCameraProvider()
    cap = cam_provider.open(camera_index)
    last_frame = None
    try:
        steps = max(1, warmup_frames)
        for _ in range(steps):
            ok, frame = cap.read()
            if ok and frame is not None:
                last_frame = frame
        if last_frame is None:
            raise CameraCaptureError(f"摄像头 #{camera_index} 未返回有效画面。")
        rgb = _frame_to_rgb(last_frame)
        jpeg_bytes, width, height = encode_jpeg_bytes(rgb, max_side=max_side, quality=quality)
        return CapturedFrame(
            jpeg_bytes=jpeg_bytes,
            width=width,
            height=height,
            camera_index=camera_index,
        )
    finally:
        cap.release()


def list_cameras(
    max_probe: int = 4, *, provider: CameraProvider | None = None
) -> list[CameraDevice]:
    cam_provider = provider or OpenCVCameraProvider()
    return cam_provider.list_devices(max_probe=max_probe)
