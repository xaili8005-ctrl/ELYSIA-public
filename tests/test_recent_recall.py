import unittest
from unittest.mock import Mock, patch

from language.context import ConversationContextProvider
from server.http_api import ElysiaHTTPServer
from tests.helpers import SystemHarness


class RecentRecallTests(unittest.TestCase):
    def setUp(self):
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.api = ElysiaHTTPServer(self.system)
        self.addCleanup(self.api.close)

    def record(self, role, text, session="A"):
        return self.system.conversation._record(role, text, {"session_id": session})

    def chat(self, text, session="A"):
        status, reply = self.api.handle_chat(text, conversation_id=session)
        self.assertEqual(status, 200)
        return reply

    def test_exact_user_quote_uses_session_role_and_original_message_id(self):
        self.harness.write_memory("用户更早发过绿叶风三个字。")
        message_id = self.record("user", "松果雨")
        self.record("assistant", "你看到松果了吗？")
        self.record("user", "另一会话消息", "B")
        analyzer = Mock()
        self.system.language.analyzer = analyzer
        with patch.object(self.system.memory, "search") as search, patch.object(self.system.model, "generate") as generate:
            reply = self.chat("我刚才发给你的三个字是什么？")
        analyzer.analyze.assert_not_called()
        search.assert_not_called()
        generate.assert_not_called()
        self.assertEqual(reply["reply"], "你刚才说的 3 个字是「松果雨」")
        self.assertEqual(reply["trust_state"], "CONFIDENT")
        self.assertEqual(reply["model"], "local-context")
        self.assertFalse(reply["memories_written"])
        self.assertFalse(self.system.db.query("SELECT 1 FROM curiosity_queue"))
        audit = self.system.db.query_one("SELECT evidence_refs FROM blackbox_events ORDER BY seq DESC")
        self.assertIn("conversation:" + message_id, audit["evidence_refs"])

    def test_user_can_quote_previous_assistant_message(self):
        self.record("user", "松果雨")
        self.record("assistant", "请继续分享。")
        self.assertEqual(self.chat("你上一句是什么？")["reply"], "我上一句是「请继续分享。」")

    def test_character_count_filters_later_messages_and_preserves_ambiguity(self):
        self.record("user", "松果雨")
        self.record("user", "这是测试用词")
        query = "我刚才发给你的三个字是什么？"
        result = self.chat(query)
        self.assertEqual(result["reply"], "你刚才说的 3 个字是「松果雨」")
        self.assertFalse(result["memories_written"])
        self.record("user", "青竹风")
        result = self.chat(query)
        self.assertEqual(result["trust_state"], "UNCERTAIN")
        self.assertIn("不止一条", result["reply"])
        self.assertEqual(self.chat("我刚才发给你的两个字是什么？", "B")["trust_state"], "UNKNOWN")

    def test_sentence_and_whole_message_have_different_granularity(self):
        full = "第一句介绍松果。最后一句介绍海风。"
        self.record("assistant", full)
        self.assertEqual(self.chat("你上一句是什么？")["reply"], "我上一句是「最后一句介绍海风。」")
        self.record("assistant", full, "B")
        self.assertEqual(self.chat("你上一条消息是什么？", "B")["reply"], f"我上一条是「{full}」")

    def test_clear_paraphrase_stays_local_and_out_of_long_term_memory(self):
        self.record("user", "松果雨")
        self.record("assistant", "收到。")
        reply = self.chat("我上一条说的是什么？")
        self.assertEqual(reply["model"], "local-context")
        self.assertEqual(reply["reply"], "你上一条是「松果雨」")
        self.assertFalse(reply["memories_written"])

    def test_verbatim_suffix_keeps_counted_recall_local(self):
        self.record("user", "纸鹤灯")
        self.record("assistant", "收到。")
        self.record("user", "顺便说一句，明天要早点出门。")
        reply = self.chat("我刚才发给你的三个字是什么？请引用原话。")
        self.assertEqual(reply["reply"], "你刚才说的 3 个字是「纸鹤灯」")
        self.assertEqual(reply["model"], "local-context")
        self.assertEqual(reply["trust_state"], "CONFIDENT")
        self.assertFalse(reply["memories_written"])

    def test_recent_reference_rejects_old_record_but_previous_message_can_quote_it(self):
        for session in ("A", "B"):
            record_id = self.record("user", "很久前的测试短语", session)
            self.system.db.execute(
                "UPDATE conversation_records SET created_at=? WHERE conversation_id=?",
                ("2026-09-01T10:00:00Z", record_id),
            )
        result = self.chat("我刚才说了什么？")
        self.assertEqual(result["trust_state"], "UNKNOWN")
        self.assertNotIn("很久前", result["reply"])
        self.assertIn("很久前", self.chat("我上一条消息是什么？", "B")["reply"])

    def test_ambiguous_short_requests_clarify_without_old_memory(self):
        self.harness.write_memory("最近读书到第三十回的前句。")
        self.record("user", "松果雨")
        for text in ("读前句", "我先说啥？"):
            with self.subTest(text=text):
                result = self.chat(text)
                self.assertEqual(result["trust_state"], "UNCERTAIN")
                self.assertEqual(result["language"]["uncertainty_reason"], "needs_clarification")
                self.assertNotIn("第三十回", result["reply"])
        self.assertFalse(self.system.db.query("SELECT 1 FROM curiosity_queue"))

    def test_missing_or_truncated_history_never_claims_original_text(self):
        self.record("user", "别的会话里的原文", "B")
        empty = self.chat("我刚才说了什么？", "A")
        self.assertEqual(empty["trust_state"], "UNKNOWN")
        self.assertNotIn("别的会话", empty["reply"])
        self.record("user", "这条消息内容较长")
        self.system.language.context_provider = ConversationContextProvider(self.system.db, max_chars=3)
        truncated = self.chat("我刚才说了什么？")
        self.assertEqual(truncated["trust_state"], "UNKNOWN")
        self.assertIn("没有完整载入", truncated["reply"])

    def test_clarification_reply_points_back_past_the_clarification_turn(self):
        self.record("user", "松果雨")
        self.record("assistant", "三个字已经收到。")
        self.chat("读前句")
        self.assertEqual(self.chat("我的")["reply"], "你刚才那条是「松果雨」")
        self.chat("读前句", "B")
        other = self.chat("我的", "B")
        self.assertEqual(other["trust_state"], "UNKNOWN")
        self.assertNotIn("松果雨", other["reply"])

    def test_first_message_requires_the_start_of_the_session(self):
        self.record("user", "第一条")
        self.record("user", "第二条")
        complete = self.system.language.context_provider
        self.system.language.context_provider = ConversationContextProvider(self.system.db, history_limit=1)
        self.assertEqual(self.chat("我最先说了什么？")["trust_state"], "UNKNOWN")
        self.system.language.context_provider = complete
        reply = self.chat("我最先说了什么？")
        self.assertEqual(reply["reply"], "你在这次会话里最先说的是「第一条」")
        self.assertEqual(reply["trust_state"], "CONFIDENT")
