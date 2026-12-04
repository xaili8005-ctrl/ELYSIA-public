"""对话链路：人格提示、证据来源、mock 降级与记忆写入（说明书 3、13、30 节）。"""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from tests.helpers import SystemHarness


class ConversationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system

    def tearDown(self) -> None:
        self.harness.close()

    def test_mock_model_is_used_without_api_key(self) -> None:
        status = self.system.model.status()
        self.assertTrue(status["mock_mode"])
        self.assertEqual(status["provider"], "mock")

    def test_chat_returns_reply_and_trust_state(self) -> None:
        result = self.system.conversation.handle_input(
            "你好，我叫凛。我喜欢在雨天读书。"
        )
        self.assertTrue(result["reply"])
        self.assertIn(
            result["trust_state"],
            {"CONFIDENT", "UNCERTAIN", "CONFLICTED", "UNKNOWN"},
        )
        self.assertTrue(result["fallback"])

    def test_chat_writes_user_memory(self) -> None:
        result = self.system.conversation.handle_input(
            "请记住：我对花粉过敏。"
        )
        self.assertGreaterEqual(len(result["memories_written"]), 1)
        self.assertEqual(result["memories_written"][0]["source_type"], "USER_PROVIDED")

    def test_explicit_memory_acknowledges_recallable_write(self) -> None:
        text = "请记住：我家的猫叫栗栗。"
        original = self.system.conversation.handle_input(text, conversation_id="desktop")
        memory, = original["memories_written"]
        self.assertEqual(memory["content"], "我家的猫叫栗栗。")
        self.assertTrue(original["reply"].startswith("记住了"))
        repeated = self.system.conversation.handle_input(text, conversation_id="desktop")
        self.assertEqual(repeated["memories_written"][0]["id"], memory["id"])
        recall = self.system.conversation.handle_input("我家的猫叫什么名字？", conversation_id="qq")
        self.assertIn("栗栗", recall["reply"])
        self.assertEqual(recall["trust_state"], "CONFIDENT")

    def test_explicit_memory_explains_context_only_and_unparsed_writes(self) -> None:
        text = "请记住：如果我养猫，就叫它栗栗。"
        contextual = self.system.conversation.handle_input(text)
        memory, = contextual["memories_written"]
        self.assertTrue(self.system.memory.get(memory["id"]).is_context_only)
        self.assertIn("还不能作为确定信息", contextual["reply"])
        self.assertNotEqual(contextual["trust_state"], "CONFIDENT")

        with patch.object(self.system.language.analyzer, "analyze", side_effect=TimeoutError):
            unparsed = self.system.conversation.handle_input("请记住，我家的猫叫栗栗。")
        memory, = unparsed["memories_written"]
        self.assertIn("context:unparsed", memory["tags"])
        self.assertIn("还不能作为确定信息", unparsed["reply"])

    def test_explicit_memory_explains_pause_or_storage_failure(self) -> None:
        text = "请记住：我家的猫叫栗栗。"
        with patch.object(self.system.subject.state, "important_writes_paused", True):
            paused = self.system.conversation.handle_input(text)
        self.assertFalse(paused["memories_written"])
        self.assertIn("写入已暂停", paused["reply"])
        self.assertNotEqual(paused["trust_state"], "CONFIDENT")

        with patch.object(self.system.memory, "write", side_effect=sqlite3.OperationalError):
            failed = self.system.conversation.handle_input(text)
        self.assertFalse(failed["memories_written"])
        self.assertIn("未能确认保存成功", failed["reply"])
        self.assertNotEqual(failed["trust_state"], "CONFIDENT")

    def test_short_greeting_is_not_stored(self) -> None:
        self.system.conversation.handle_input("你好")
        self.assertEqual(self.system.memory.stats()["total"], 0)

    def test_person_ambiguity_cannot_make_a_location_question_confident(self) -> None:
        self.system.conversation.handle_input("小岚在书桌边整理信封，小苓在窗边整理信封。", conversation_id="A")
        result = self.system.conversation.handle_input("她在哪里整理信封？", conversation_id="A")
        self.assertEqual(result["trust_state"], "UNCERTAIN")
        self.assertEqual(result["language"]["uncertainty_reason"], "needs_clarification")
        self.assertIn("context:question", result["memories_written"][0]["tags"])
        self.assertTrue(any(item["evidence_status"] == "reference_unverified" for item in result["memories_used"]))

    def test_conversation_is_recorded(self) -> None:
        self.system.conversation.handle_input("今天有点累。")
        history = self.system.conversation.history(limit=10)
        roles = {item["role"] for item in history}
        self.assertIn("user", roles)
        self.assertIn("assistant", roles)

    def test_status_contains_core_systems(self) -> None:
        status = self.system.status()
        for key in ("subject", "personality", "memory", "model", "sleep", "ais"):
            self.assertIn(key, status)
        self.assertEqual(status["identity"]["name"], "爱莉希雅")


if __name__ == "__main__":
    unittest.main()
