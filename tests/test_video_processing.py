"""视频输入、PCM/WAV 转换和 ASR 路由回归测试，不调用付费 API。"""
import io
import json
import subprocess
import unittest
import wave
from pathlib import Path
from unittest.mock import patch, MagicMock

from config.settings import Settings
from model.model_adapter import DeepSeekAdapter
from model.video_processor import VideoProcessor, VideoProcessingError
from model.model_manager import ModelManager
from tests.test_http_api import HttpApiTests


class VideoProcessingTests(unittest.TestCase):
    def test_offline_chat_cannot_route_to_cloud(self):
        manager = ModelManager(Settings(offline=True, model_api_key="test"))
        self.assertTrue(manager.mock_mode)
        self.assertFalse(manager.status()["web_search_enabled"])

    def test_offline_rejected_before_read_or_upload(self):
        processor = VideoProcessor(Settings(offline=True, model_api_key="test"))
        with self.assertRaisesRegex(VideoProcessingError, "离线"):
            processor.analyze("missing.mp4")

    def test_adapter_receives_proxy_policy(self):
        settings = Settings(
            model_proxy_url="http://127.0.0.1:7897",
            model_proxy_fallback_direct=False,
        )
        with patch("model.video_processor.DeepSeekAdapter") as adapter:
            VideoProcessor(settings)
        self.assertEqual(adapter.call_args.kwargs["proxy_url"], settings.model_proxy_url)
        self.assertFalse(adapter.call_args.kwargs["proxy_fallback_direct"])

    def test_pcm_gets_valid_wav_header(self):
        processor = VideoProcessor(Settings())
        pcm = b"\x00\x00" * 16000
        with patch.object(processor, "_run", return_value=subprocess.CompletedProcess([], 0, pcm, b"")):
            audio = processor._extract_audio("ffmpeg", Path("clip.mp4"))
        with wave.open(io.BytesIO(audio), "rb") as wav:
            self.assertEqual(wav.getnframes(), 16000)
            self.assertEqual(wav.getframerate(), 16000)
            self.assertEqual(wav.readframes(16000), pcm)

    def test_sample_does_not_seek_past_end(self):
        times = VideoProcessor._frame_times(120)
        self.assertEqual(len(times), 8)
        self.assertLess(max(times), 120)

    def test_asr_url_for_root_and_versioned_bases(self):
        for base in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
            adapter = DeepSeekAdapter("test", base_url=base)
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps({"text": "hello"}).encode()
            with patch("urllib.request.urlopen", return_value=response) as call:
                self.assertEqual(adapter.transcribe_audio(b"audio"), "hello")
                self.assertEqual(call.call_args.args[0].full_url, "https://api.deepseek.com/v1/tools/asr")


class VideoHttpTests(HttpApiTests):
    def test_missing_video_path_returns_400(self):
        code, body = self._post("/video/analyze", {})
        self.assertEqual(code, 400)
        self.assertIn("error", body)

    def test_invalid_video_request_returns_400(self):
        code, body = self._post("/video/analyze", [])
        self.assertEqual(code, 400)

    def test_video_error_is_not_server_crash(self):
        with patch.object(self.harness.system.elysia, "analyze_video", side_effect=VideoProcessingError("无效视频")):
            code, body = self._post("/video/analyze", {"path": "bad.mp4"})
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "无效视频")
