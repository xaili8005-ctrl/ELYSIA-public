"""Run manual research with a temporary database and mocked web results."""
from __future__ import annotations

import json
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from model.model_adapter import DeepSeekAdapter, ModelCallError, ModelResponse
from tests.helpers import SystemHarness


class PublicWebResearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.elysia = self.system.elysia

    def enable_provider(self):
        status = patch.object(
            self.system.model, "status",
            return_value={"web_search_enabled": True, "mock_mode": False},
        )
        status.start()
        self.addCleanup(status.stop)

    def test_self_selects_authorized_topic_and_saves_review_note_without_memory(self):
        self.enable_provider()
        private = self.system.learning.enqueue(
            "私人话题", source="dialogue_uncertainty", reason="内部缺口",
        )
        earlier = self.elysia.suggest_public_research("红楼梦不同版本")
        chosen = self.elysia.suggest_public_research("红楼梦正文与脂批的区别")
        self.harness.db.execute(
            "UPDATE curiosity_queue SET priority = 1 WHERE item_id IN (?, ?)",
            (chosen["item_id"], private["item_id"]),
        )
        response = ModelResponse(
            "查到的说法：正文与批语属于不同层次。未核实：具体版本差异。",
            "deepseek", "deepseek-flash", 1.0,
            sources=[{"title": "资料", "url": "https://example.org/source"}] * 2,
        )
        with patch.object(self.system.model, "generate", return_value=response) as generate:
            result = self.elysia.research_cycle()
            generate.assert_called_once()
            self.assertEqual(result["topic"], chosen["topic"])
            self.assertNotIn(private["topic"], str(generate.call_args))
            self.assertNotIn(earlier["topic"], str(generate.call_args))
            session_id = result["session_id"]
            self.assertFalse(self.system.learning_sessions.research_public_web(session_id, "")["saved"])
            generate.assert_called_once()

        self.assertTrue(result["saved"])
        self.assertEqual(len(result["sources"]), 1)
        session = self.elysia.learning_session(session_id)
        self.assertEqual((session["stage"], session["source_type"]), ("WEB_REVIEW", "HYPOTHESIS"))
        self.assertEqual((session["external_calls"], session["total_attempts"]), (1, 1))
        self.assertIsNone(session["memory_id"])
        self.assertFalse(self.elysia.verify_learning(session_id)["ok"])
        self.assertFalse(self.harness.db.query("SELECT id FROM memories"))
        self.assertIn("https://example.org/source", self.elysia.web_research_notes()[0]["note"])

    def test_unavailable_provider_leaves_topic_in_queue_and_missing_citations_save_no_note(self):
        self.elysia.suggest_public_research("公开话题")
        self.assertEqual(self.elysia.research_cycle()["decision"], "WEB_UNAVAILABLE")
        self.assertFalse(self.harness.db.query("SELECT session_id FROM learning_sessions"))
        self.enable_provider()
        response = ModelResponse(
            "无引用的回答", "deepseek", "deepseek-flash", 1.0,
            sources=[{"url": "file:///private.txt"}],
        )
        with patch.object(self.system.model, "generate", return_value=response):
            result = self.elysia.research_cycle()
        self.assertFalse(result["saved"])
        self.assertEqual(self.elysia.learning_session(result["session_id"])["external_calls"], 1)
        self.assertEqual(self.elysia.web_research_notes(), [])

    def test_adapter_caps_research_request_and_does_not_retry_network_failure(self):
        adapter = DeepSeekAdapter("test", model="deepseek-flash", max_retries=2)
        with patch.object(adapter, "_open", side_effect=OSError("offline")) as transport:
            with self.assertRaises(ModelCallError):
                adapter.generate(
                    [{"role": "user", "content": "公开主题"}], {"public_web_research": True},
                )
        transport.assert_called_once()
        body = json.loads(transport.call_args.args[0].data)
        self.assertEqual(body["max_tokens"], 1200)
        self.assertIn({"type": "deepseek_web_search"}, body["tools"])


class ModelTransportTests(unittest.TestCase):
    def test_client_error_is_not_retried(self):
        adapter = DeepSeekAdapter("test", max_retries=3)
        error = urllib.error.HTTPError(
            "https://api.deepseek.com/v1/chat/completions",
            401,
            "Unauthorized",
            {},
            None,
        )
        with patch.object(adapter, "_open", side_effect=error) as transport:
            with self.assertRaises(ModelCallError):
                adapter.generate([{"role": "user", "content": "hello"}])
        transport.assert_called_once()
        error.close()

    def test_server_error_is_retried(self):
        adapter = DeepSeekAdapter("test", max_retries=1)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        }).encode()
        error = urllib.error.HTTPError(
            "https://api.deepseek.com/v1/chat/completions",
            503,
            "Unavailable",
            {},
            None,
        )
        with patch.object(adapter, "_open", side_effect=[error, response]) as transport:
            with patch("model.model_adapter.time.sleep"):
                result = adapter.generate([{"role": "user", "content": "hello"}])
        self.assertEqual(result.text, "ok")
        self.assertEqual(transport.call_count, 2)
        error.close()
