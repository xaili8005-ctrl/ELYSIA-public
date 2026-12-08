from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config.settings import Settings
from model.model_adapter import ModelCallError, OpenAICompatibleAdapter
from model.model_manager import ModelManager
from model.profiles import apply_profile
from model.usage import UsageLedger


class ModelProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ledger = UsageLedger(self.root / "model-usage.sqlite3")

    def adapter(self):
        return OpenAICompatibleAdapter(
            "test-secret", "https://model.test/v1", "deepseek-flash", max_retries=0,
            usage_ledger=self.ledger,
        )

    def test_disabled_profile_keeps_request_unchanged(self):
        body = {"model": "deepseek-flash", "max_tokens": 256}
        self.assertEqual(apply_profile(body, "chat", False), body)
        self.assertNotIn("temperature", body)

    def test_every_profile_uses_supported_parameters_and_task_cap(self):
        expected = {
            "chat": (512, 0.7, None),
            "translation": (512, 0.2, None),
            "proofreading": (512, 0.1, None),
            "file_qa": (512, 0.1, "json_object"),
            "ocr": (320, None, "json_object"),
        }
        for name, (limit, temperature, response_format) in expected.items():
            with self.subTest(profile=name):
                body = apply_profile({"top_p": 0.5}, name, True)
                self.assertEqual(body["max_tokens"], limit)
                self.assertEqual(body.get("temperature"), temperature)
                self.assertNotIn("top_p", body)
                if name == "ocr":
                    self.assertNotIn("thinking", body)
                else:
                    self.assertEqual(body["thinking"], {"type": "disabled"})
                self.assertEqual(body.get("response_format"),
                                 {"type": response_format} if response_format else None)
                if name == "chat":
                    self.assertEqual(body.get("frequency_penalty"), 0.2)

    def test_adapter_sends_profile_and_rejects_length_truncation(self):
        adapter = self.adapter()
        payload = {"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
                   "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}
        with patch.object(adapter, "_open", return_value=BytesIO(json.dumps(payload).encode())) as send:
            with self.assertRaisesRegex(ModelCallError, "长度上限"):
                adapter.generate([{"role": "user", "content": "test"}],
                                 {"model_profile": "chat", "model_profile_enabled": True})
        request = send.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(body["max_tokens"], 512)
        self.assertEqual(body["temperature"], 0.7)
        self.assertEqual(body["frequency_penalty"], 0.2)
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertNotIn("top_p", body)

    def test_manager_maps_chat_translation_and_proofreading_profiles(self):
        settings = Settings(data_dir=self.root, model_api_key="test", offline=False,
                            profile_chat_enabled=True, profile_translation_enabled=True,
                            profile_proofreading_enabled=False)
        manager = ModelManager(settings)
        self.assertEqual(manager._usage_context({})["model_profile"], "chat")
        self.assertTrue(manager._usage_context({})["model_profile_enabled"])
        translation = manager._usage_context({"purpose": "translation"})
        self.assertEqual(translation["model_profile"], "translation")
        self.assertTrue(translation["model_profile_enabled"])
        proofreading = manager._usage_context({"purpose": "proofreading"})
        self.assertEqual(proofreading["model_profile"], "proofreading")
        self.assertFalse(proofreading["model_profile_enabled"])

    def test_profile_switches_are_independent_and_default_off(self):
        names = ("chat", "translation", "proofreading", "file_qa", "ocr")
        settings = Settings()
        self.assertTrue(all(not getattr(settings, f"profile_{name}_enabled") for name in names))
        with patch.dict(os.environ, {"DH_PROFILE_OCR_ENABLED": "true",
                                     "DH_PROFILE_CHAT_ENABLED": "false",
                                     "DH_PROFILE_TRANSLATION_ENABLED": "false",
                                     "DH_PROFILE_PROOFREADING_ENABLED": "false",
                                     "DH_PROFILE_FILE_QA_ENABLED": "false"}):
            configured = Settings.from_env()
        self.assertTrue(configured.profile_ocr_enabled)
        self.assertFalse(configured.profile_chat_enabled)
        self.assertFalse(configured.profile_file_qa_enabled)


if __name__ == "__main__":
    unittest.main()
