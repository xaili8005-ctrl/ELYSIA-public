import os
import unittest
from unittest.mock import patch

from config.settings import Settings
from language.context_filter import ContextItem, select_context
from language.contracts import TurnRequest
from model.model_adapter import ModelResponse
from tests.helpers import SystemHarness


class ContextFilterTests(unittest.TestCase):
    def test_filter_switch_and_budget_are_configurable(self):
        with patch.dict(os.environ, {"DH_CONTEXT_FILTER_ENABLED": "true",
                                     "DH_CONTEXT_FILTER_MAX_ITEMS": "7",
                                     "DH_CONTEXT_FILTER_MAX_CHARS": "4321"}):
            settings = Settings.from_env()
        self.assertTrue(settings.context_filter_enabled)
        self.assertEqual(settings.context_filter_max_items, 7)
        self.assertEqual(settings.context_filter_max_chars, 4321)

    def history(self, *rows):
        return tuple(ContextItem(str(index), role, text, 1000 - index, user)
                     for index, (role, text, user) in enumerate(rows))

    def test_quote_and_followup_survive_noise(self):
        history = self.history(
            ("user", "会议 14:30 开始", "13"),
            ("user", "无关消息一", "20"),
            ("user", "无关消息二", "21"),
            ("assistant", "第一种是二分，第二种是哈希", "10"),
            ("user", "无关消息三", "22"),
        )
        selected = select_context("那第二种呢？", history, max_items=3, max_chars=500,
                                  now=1000, quoted_id="0", user_id="13")
        self.assertIn("0", {item.id for item in selected.items})
        self.assertIn("3", {item.id for item in selected.items})
        self.assertIn("quoted", selected.reasons["0"])
        self.assertLessEqual(selected.selected_count, 3)

    def test_correction_keeps_old_and_new_original(self):
        history = self.history(
            ("user", "活动在周六", "13"),
            ("user", "更正：活动改到周日", "13"),
            ("user", "今晚吃面条", "14"),
        )
        selected = select_context("活动到底哪天？", history, max_items=3, max_chars=500,
                                  now=1000, user_id="13")
        self.assertEqual({item.id for item in selected.items}, {"0", "1", "2"})
        self.assertIn("correction_pair", selected.reasons["0"])
        self.assertIn("correction_original", selected.reasons["1"])

    def test_same_nickname_users_are_not_merged(self):
        history = self.history(
            ("user", "我喜欢辣", "13"),
            ("user", "我不吃辣", "14"),
            ("user", "今晚吃面条", "15"),
        )
        selected = select_context("我平时喜欢什么口味？", history, max_items=3, max_chars=500,
                                  now=1000, user_id="13")
        self.assertIn("0", {item.id for item in selected.items})
        self.assertIn("same_user", selected.reasons["0"])
        self.assertNotEqual(history[0].user, history[1].user)

    def test_relevant_older_topic_beats_recent_noise(self):
        history = self.history(
            ("user", "代码方案使用二分查找", "13"),
            ("user", "晚餐吃番茄鸡蛋面", "14"),
            ("user", "天气下雨", "15"),
            ("user", "电影晚上八点", "16"),
        )
        selected = select_context("代码方案怎么选？", history, max_items=2, max_chars=500,
                                  now=1000, user_id="13")
        self.assertIn("0", {item.id for item in selected.items})
        self.assertNotIn("1", {item.id for item in selected.items})

    def test_protected_budget_overflow_uses_bounded_fallback(self):
        history = self.history(
            ("user", "活动在周六", "13"),
            ("user", "更正：活动改到周日", "13"),
            ("user", "今晚吃面条", "14"),
        )
        selected = select_context("活动哪天？", history, max_items=1, max_chars=500,
                                  now=1000, user_id="13")
        self.assertEqual(selected.fallback_reason, "protected_budget_exceeded")
        self.assertLessEqual(selected.selected_count, 1)

    def test_selection_records_counts_and_reasons(self):
        history = self.history(
            ("user", "读书会聊小说", "13"),
            ("user", "晚餐吃面条", "14"),
            ("assistant", "可以聊散文", "10"),
        )
        selected = select_context("读书会聊什么？", history, max_items=2, max_chars=500,
                                  now=1000, user_id="13")
        self.assertEqual(selected.candidate_count, 3)
        self.assertEqual(selected.selected_count, 2)
        self.assertEqual(selected.dropped_count, 1)
        self.assertTrue(all(selected.reasons[item.id] for item in selected.items))
        self.assertLessEqual(selected.input_chars, 500)


    def test_backend_filters_only_prompt_history_and_keeps_original_context(self):
        harness = SystemHarness()
        self.addCleanup(harness.close)
        harness.settings.context_filter_enabled = True
        harness.settings.context_filter_max_items = 2
        harness.settings.context_filter_max_chars = 6000
        with patch.object(harness.system.model, "generate",
                          return_value=ModelResponse("收到", "mock", "mock-local", 1)) as generate:
            harness.system.conversation.handle_input("代码方案使用二分查找")
            harness.system.conversation.handle_input("晚餐吃番茄鸡蛋面")
            harness.system.conversation.handle_input("外面下雨")
            harness.system.conversation.handle_input("代码方案怎么选？")
        messages = generate.call_args.args[0]
        history = "\n".join(item["content"] for item in messages[1:-1])
        self.assertIn("二分查找", history)
        self.assertNotIn("番茄鸡蛋面", history)
        self.assertIn("本轮上下文筛选", messages[0]["content"])
        original = harness.system.language.context(TurnRequest("代码方案怎么选？"))
        self.assertGreater(len(original.history), len(messages) - 2)


if __name__ == "__main__":
    unittest.main()
