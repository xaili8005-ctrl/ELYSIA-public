"""爱莉希雅笔记本前置摄像头视觉感知模块。"""
from vision.camera_capture import (
    CameraCaptureError,
    CameraDevice,
    CapturedFrame,
    OpenCVCameraProvider,
    encode_jpeg_bytes,
    list_cameras,
)
from vision.change_detector import ChangeDetector, ChangeResult
from vision.vision_processor import VisionError, VisionProcessor, VisionResult
from vision.watch_session import WatchSessionManager

__all__ = [
    "CameraCaptureError",
    "CameraDevice",
    "CapturedFrame",
    "ChangeDetector",
    "ChangeResult",
    "OpenCVCameraProvider",
    "VisionError",
    "VisionProcessor",
    "VisionResult",
    "WatchSessionManager",
    "encode_jpeg_bytes",
    "list_cameras",
]
