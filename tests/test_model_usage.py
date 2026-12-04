from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from model.embedding_client import OpenAICompatibleEmbedding
from model.model_adapter import ModelCallError, OpenAICompatibleAdapter
from model.model_manager import ModelManager
from model.usage import UsageLedger, UsageUnavailable
from config.settings import Settings
from scripts.model_usage_report import CHINA, daily_report
from scripts.qq_bridge import Bridge


def shared_rows(path):
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("SELECT outcome FROM model_attempts")]
    finally:
        connection.close()


class ModelUsageTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.ledger = UsageLedger(self.root / "model-usage.sqlite3")
        self.day = datetime.now(CHINA).date()

    def report(self, *extras):
        return daily_report([self.ledger.path, *extras], self.day)

    def adapter(self, **options):
        return OpenAICompatibleAdapter("test-secret", "https://model.test/v1", "example", max_retries=1,
                                       usage_ledger=self.ledger, **options)

    def test_transport_retry_and_malformed_result_keep_distinct_attempts(self):
        payload = {"choices": [{"message": {"content": "not JSON"}}],
                   "usage": {"prompt_tokens": 4, "completion_tokens": 3, "prompt_cache_hit_tokens": 2}}
        (self.root / "model-usage-prices.json").write_text(json.dumps({"currency": "CNY", "models": {
            "openai-compatible/example": {"input_per_million": "2", "output_per_million": "4",
                                          "cached_input_per_million": "1"}}}), encoding="utf-8")
        adapter = self.adapter()
        with patch.object(adapter, "_open", side_effect=[TimeoutError(), BytesIO(json.dumps(payload).encode())]) as send, \
                patch("model.model_adapter.time.sleep"):
            with self.assertRaises(ModelCallError):
                adapter.generate([{"role": "user", "content": "private-test-text"}], {"json_only": True})
        self.assertEqual(send.call_count, 2)
        total = self.report()["total"]
        self.assertEqual(total["requests"], 1)
        self.assertEqual(total["remote_attempts"], 2)
        self.assertEqual(total["outcomes"], {"failed": 2})
        self.assertEqual(total["known_tokens"]["total_tokens"], 7)
        self.assertEqual(total["unknown_usage_attempts"], 1)
        self.assertEqual(total["estimated_cost_by_currency"], {"CNY": "0.000018"})
        self.assertNotIn(b"private-test-text", self.ledger.path.read_bytes())
        self.assertNotIn(b"test-secret", self.ledger.path.read_bytes())

    def test_proxy_fallback_counts_both_requests(self):
        adapter = self.adapter(proxy_url="http://proxy.test:8080")
        payload = {"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 12}}
        with patch.object(adapter._proxy_opener, "open", side_effect=TimeoutError) as proxy, \
                patch("model.model_adapter.urllib.request.urlopen", return_value=BytesIO(json.dumps(payload).encode())) as direct:
            self.assertEqual(adapter.generate([{"role": "user", "content": "test"}]).text, "ok")
        self.assertEqual((proxy.call_count, direct.call_count), (1, 1))
        total = self.report()["total"]
        self.assertEqual((total["requests"], total["remote_attempts"]), (1, 2))
        self.assertEqual(total["outcomes"], {"failed": 1, "ok": 1})

    def test_unavailable_ledger_blocks_before_network(self):
        self.ledger.path.mkdir()
        adapter = self.adapter()
        with patch.object(adapter, "_open") as send:
            with self.assertRaises(UsageUnavailable):
                adapter.generate([{"role": "user", "content": "test"}])
        send.assert_not_called()

    def test_daily_report_merges_real_counts_preserves_pending_and_separates_mock(self):
        self.ledger.start("interrupted", "chat", "user", "backend", "provider", "model")
        self.ledger.local("offline", "chat", "user", "backend", "mock", "mock-local")
        second = UsageLedger(self.root / "bridge.sqlite3")
        embedding = OpenAICompatibleEmbedding("test", "https://model.test/v1", "embedding", usage_ledger=second)
        payload = {"data": [{"index": 0, "embedding": [0.1]}], "usage": {"input_tokens": 10, "total_tokens": 10}}
        with patch("model.embedding_client.urllib.request.urlopen", return_value=BytesIO(json.dumps(payload).encode())):
            self.assertEqual(embedding.embed(["test"])[0].vector, [0.1])
        result = self.report(second.path, second.path)
        total = result["total"]
        self.assertEqual(total["outcomes"], {"local": 1, "ok": 1, "pending": 1})
        self.assertEqual(total["known_tokens"]["total_tokens"], 10)
        self.assertEqual(total["unresolved_attempts"], 1)
        self.assertEqual(total["unknown_usage_attempts"], 1)
        self.assertEqual(total["price_unconfigured_attempts"], 2)
        self.assertEqual(sum(item["remote_attempts"] for item in result["breakdown"]), total["remote_attempts"])

    def test_leftover_pending_attempts_are_reconciled_at_startup(self):
        self.ledger.start("cut-off", "chat", "user", "backend", "provider", "model")
        self.assertEqual(UsageLedger(self.ledger.path).close_pending(grace_seconds=0), 1)
        total = self.report()["total"]
        self.assertEqual(total["outcomes"], {"interrupted": 1})
        self.assertEqual(total["unresolved_attempts"], 0)
        self.assertEqual(total["unknown_usage_attempts"], 1)

    def test_bridge_startup_reconciles_shared_ledger(self):
        cfg = dict(self_id=1, peer_id=2, event_token="t", qq_token="t",
                   qq_url="http://qq", elysia_url="http://elysia",
                   database=str(self.root / "events.db"))
        shared = UsageLedger(Path(cfg["database"]).with_name("model-usage.sqlite3"))
        shared.start("cut-off", "qq_group_chat", "proactive", "qq_group", "p", "m")
        connection = sqlite3.connect(shared.path)
        try:
            with connection:
                connection.execute("UPDATE model_attempts SET started_at=started_at-3600")
        finally:
            connection.close()
        bridge = Bridge(cfg, lambda *args: {})
        self.addCleanup(bridge.db.close)
        self.assertEqual(shared_rows(shared.path), ["interrupted"])

    def test_background_usage_failure_pauses_and_user_call_marks_error(self):
        (self.root / "model-usage.sqlite3").mkdir()
        manager = ModelManager(Settings(data_dir=self.root, model_api_key="test-secret", offline=False))
        with self.assertRaisesRegex(ModelCallError, "后台任务已暂停"):
            manager.generate([{"role": "user", "content": "learn"}],
                             {"purpose": "learning"})
        reply = manager.generate([{"role": "user", "content": "hi"}])
        self.assertTrue(reply.fallback)
        self.assertIn("模型用量账本不可用", reply.error)
