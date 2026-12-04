import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config.settings import Settings
from model.difficulty import COMPLEX, FLASH, SIMPLE, TaskFeatures, classify_task
from model.model_adapter import ModelCallError, ModelResponse
from model.model_manager import ModelManager


class DifficultyAuditTests(unittest.TestCase):
    def test_complex_and_simple_tasks_are_both_fixed_flash(self):
        for text, level in (("比较这两个方案的优劣", COMPLEX), ("你好", SIMPLE)):
            with self.subTest(text=text):
                decision = classify_task(TaskFeatures(text=text))
                self.assertEqual(decision.level, level)
                self.assertEqual(decision.route, FLASH)
                self.assertIn("fixed_flash", decision.reasons)

    def test_image_is_audited_but_never_changes_model(self):
        decision = classify_task(TaskFeatures(text="比较两张图片", has_image=True))
        self.assertEqual(decision.level, COMPLEX)
        self.assertEqual(decision.route, FLASH)
        self.assertIn("image_requires_flash", decision.reasons)

    def test_context_and_request_size_are_complexity_signals(self):
        for features in (
            TaskFeatures(text="你好", context_chars=6001),
            TaskFeatures(text="你好", context_items=13),
            TaskFeatures(text="长" * 801),
        ):
            with self.subTest(features=features):
                self.assertEqual(classify_task(features).level, COMPLEX)

    def test_strict_format_citation_and_structural_flags_are_complex(self):
        for features in (
            TaskFeatures(text="读取文件", has_file=True, requires_json=True),
            TaskFeatures(text="报名截止时间", has_file=True, requires_citation=True),
            TaskFeatures(text="那第二种呢？", followup=True),
            TaskFeatures(text="活动到底哪天？", correction=True),
            TaskFeatures(text="我平时喜欢什么口味？", identity_sensitive=True),
        ):
            with self.subTest(features=features):
                self.assertEqual(classify_task(features).level, COMPLEX)

    def test_quote_alone_is_not_complex(self):
        decision = classify_task(TaskFeatures(text="会议几点开始？", quoted=True))
        self.assertEqual(decision.level, SIMPLE)
        self.assertEqual(decision.route, FLASH)

    def test_hypothesis_and_reported_attribution_are_complex(self):
        for text in ("假如我喜欢辣会怎样？", "小王说他喜欢辣。"):
            with self.subTest(text=text):
                self.assertEqual(classify_task(TaskFeatures(text=text)).level, COMPLEX)

    def test_plain_negation_is_not_automatically_complex(self):
        self.assertEqual(classify_task(TaskFeatures(text="我不喜欢辣。")).level, SIMPLE)

    def test_decision_is_json_serializable_and_reasons_are_unique(self):
        payload = classify_task(TaskFeatures(text="比较方案", has_file=True)).as_dict()
        self.assertEqual(payload["route"], FLASH)
        self.assertEqual(len(payload["reasons"]), len(set(payload["reasons"])))

    def test_audit_setting_defaults_off_and_is_explicit(self):
        defaults = Settings()
        self.assertFalse(defaults.difficulty_audit_enabled)
        with patch.dict(os.environ, {"DH_DIFFICULTY_AUDIT_ENABLED": "true"}):
            self.assertTrue(Settings.from_env().difficulty_audit_enabled)


class ModelManagerAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def manager(self, *, audit=True):
        return ModelManager(Settings(
            data_dir=self.root, model_api_key="test-key", offline=False,
            model_provider="deepseek", model_name="deepseek-flash",
            difficulty_audit_enabled=audit, allow_mock_fallback=False,
        ))

    @staticmethod
    def response():
        return ModelResponse("ok", "deepseek", "deepseek-flash", 1)

    def test_audit_records_reason_without_changing_flash(self):
        manager = self.manager()
        adapter = manager.router.primary()
        with patch.object(adapter, "generate", return_value=self.response()) as generate:
            result = manager.generate(
                [{"role": "user", "content": "比较两个方案"}],
                {"task_features": {"text": "比较两个方案"}},
            )
        self.assertEqual(result.model, "deepseek-flash")
        context = generate.call_args.args[1]
        self.assertEqual(context["difficulty_route"]["route"], FLASH)
        self.assertEqual(context["difficulty_route"]["level"], COMPLEX)
        self.assertFalse(hasattr(manager, "complex_adapter"))

    def test_disabled_audit_does_not_add_route_metadata(self):
        manager = self.manager(audit=False)
        with patch.object(manager.router.primary(), "generate", return_value=self.response()) as generate:
            manager.generate(
                [{"role": "user", "content": "比较两个方案"}],
                {"task_features": {"text": "比较两个方案"}},
            )
        self.assertNotIn("difficulty_route", generate.call_args.args[1])

    def test_truncation_does_not_trigger_a_second_model_call(self):
        manager = self.manager()
        with patch.object(
            manager.router.primary(), "generate",
            side_effect=ModelCallError("模型输出达到长度上限，内容不完整"),
        ) as generate:
            with self.assertRaisesRegex(ModelCallError, "长度上限"):
                manager.generate(
                    [{"role": "user", "content": "你好"}],
                    {"task_features": {"text": "你好"}},
                )
        generate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
