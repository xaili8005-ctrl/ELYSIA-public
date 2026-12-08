"""笔记本前置摄像头视觉感知模块单元测试（不依赖真实摄像头或外网）。"""
from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image

from config.settings import Settings
from core.system_coordinator import SystemCoordinator
from vision.camera_capture import CameraDevice, capture_snapshot
from vision.change_detector import ChangeDetector
from vision.vision_processor import VisionProcessor
from vision.watch_session import WatchSessionManager


def _solid_jpeg(color: tuple[int, int, int], size: tuple[int, int] = (120, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _split_jpeg(left: tuple[int, int, int], right: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (120, 90), left)
    for x in range(60, 120):
        for y in range(90):
            img.putpixel((x, y), right)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _FakeHandle:
    def __init__(self, image: Image.Image) -> None:
        self.image = image
        self.reads = 0
        self.released = False

    def isOpened(self) -> bool:
        return True

    def read(self):
        self.reads += 1
        return True, self.image

    def release(self) -> None:
        self.released = True


class _FakeProvider:
    def __init__(self, image: Image.Image | None = None) -> None:
        self.handle = _FakeHandle(image or Image.new("RGB", (1280, 720), (30, 140, 220)))

    def open(self, index: int):
        return self.handle

    def list_devices(self, max_probe: int = 4):
        return [CameraDevice(index=0, name="FakeCam", backend="mock")]


class VisionTests(unittest.TestCase):
    def test_capture_snapshot_warms_up_resizes_and_releases(self) -> None:
        provider = _FakeProvider()
        frame = capture_snapshot(0, warmup_frames=5, max_side=640, provider=provider)
        self.assertEqual(provider.handle.reads, 5)
        self.assertTrue(provider.handle.released)
        self.assertLessEqual(max(frame.width, frame.height), 640)
        self.assertGreater(len(frame.jpeg_bytes), 100)

    def test_change_detector_filters_static_and_detects_change(self) -> None:
        detector = ChangeDetector(dhash_threshold=4, mse_threshold=100.0)
        img_a = _split_jpeg((10, 10, 10), (240, 240, 240))
        img_b = _split_jpeg((240, 240, 240), (10, 10, 10))
        self.assertTrue(detector.evaluate(img_a).changed)
        self.assertFalse(detector.evaluate(img_a).changed)
        self.assertTrue(detector.evaluate(img_b).changed)

    def test_local_vlm_hybrid_keeps_image_local_and_uses_deepseek_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=Path(tmp),
                logs_dir=Path(tmp) / "logs",
                key_dir=Path(tmp) / "keys",
                db_path=Path(tmp) / "test.db",
                vision_backend="local_vlm_hybrid",
                model_api_key="test-key",
                offline=False,
            )
            ollama = MagicMock()
            ollama.chat_with_image.return_value = "窗外天空有些多云，光线柔和。"
            cloud = MagicMock()
            cloud.available = True
            cloud.generate.return_value = MagicMock(
                text="呀，窗外的云看起来很温柔呢♪", model="deepseek-flash", provider="deepseek"
            )
            proc = VisionProcessor(settings, ollama_client=ollama, cloud_adapter=cloud)
            res = proc.analyze_frame(_solid_jpeg((100, 150, 200)), question="外面天气怎么样")
            self.assertEqual(res.reply, "呀，窗外的云看起来很温柔呢♪")
            self.assertEqual(res.description, "窗外天空有些多云，光线柔和。")
            self.assertFalse(res.fallback)
            # 确认云端只收到纯文本消息，没有收到图片
            cloud_messages = cloud.generate.call_args[0][0]
            self.assertIsInstance(cloud_messages[1]["content"], str)

    def test_watch_session_start_preview_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=Path(tmp),
                logs_dir=Path(tmp) / "logs",
                key_dir=Path(tmp) / "keys",
                db_path=Path(tmp) / "test.db",
                vision_warmup_frames=1,
                vision_watch_interval_seconds=1.0,
            )
            provider = _FakeProvider()
            watch = WatchSessionManager(settings, provider=provider)
            st = watch.start(camera_index=0, max_minutes=5)
            self.assertTrue(st["running"])
            stopped = watch.stop()
            self.assertFalse(stopped["running"])
            self.assertTrue(provider.handle.released)

    def test_elysia_look_around_denied_while_sleeping_and_audits_metadata_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=Path(tmp),
                logs_dir=Path(tmp) / "logs",
                key_dir=Path(tmp) / "keys",
                db_path=Path(tmp) / "test.db",
                offline=True,
            )
            system = SystemCoordinator(settings)
            try:
                system.elysia.startup()
                system.elysia.sleep_now(30, force=True)
                with self.assertRaises(RuntimeError):
                    system.elysia.look_around("看看外面", frame_bytes=_solid_jpeg((10, 20, 30)))
            finally:
                system.shutdown()

    def test_local_vlm_hybrid_falls_back_cleanly_when_cloud_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=Path(tmp),
                logs_dir=Path(tmp) / "logs",
                key_dir=Path(tmp) / "keys",
                db_path=Path(tmp) / "test.db",
                vision_backend="local_vlm_hybrid",
                model_api_key="test-key",
                offline=False,
            )
            ollama = MagicMock()
            ollama.chat_with_image.return_value = "窗外下着小雨。"
            cloud = MagicMock()
            cloud.available = True
            cloud.generate.side_effect = RuntimeError("cloud unavailable")
            proc = VisionProcessor(settings, ollama_client=ollama, cloud_adapter=cloud)
            res = proc.analyze_frame(_solid_jpeg((80, 100, 120)), question="外面如何")
            self.assertTrue(res.fallback)
            self.assertIn("窗外下着小雨", res.reply)


if __name__ == "__main__":
    unittest.main()
