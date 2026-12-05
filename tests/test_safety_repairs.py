"""Regression checks for wake-up delivery, disclosure and audit verification."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from blackbox.blackbox_manager import BlackboxManager
from blackbox.event_chain import compute_event_hash
from core.utils import hash_payload
from server.http_api import ElysiaHTTPServer
from tests.helpers import SystemHarness
from tests.test_sleep_dream import make_dream


class SafetyRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system

    def test_queued_chat_is_delivered_once_to_the_original_session_on_wake(self):
        api = ElysiaHTTPServer(self.system)
        sleep = self.system.sleep
        sleep.state_machine.force("LIGHT_SLEEP")
        message = "我喜欢散步，醒来以后再回复我。"
        code, reply = api.handle_chat(message, "sleep-session")
        self.assertEqual(code, 200)
        self.assertEqual(reply["memories_written"], [])
        self.assertEqual(api.handle_history(conversation_id="sleep-session")[1]["count"], 0)

        self.assertEqual(self.system.elysia.wake()["resumed_messages"], 1)
        self.assertEqual(self.system.elysia.wake()["resumed_messages"], 0)
        _, history = api.handle_history(conversation_id="sleep-session")
        self.assertEqual([item["role"] for item in history["items"]], ["user", "assistant"])
        self.assertEqual(history["items"][0]["text"], message)
        self.assertEqual(api.handle_history(conversation_id="other")[1]["count"], 0)
        self.assertEqual(len(self.system.conversation.history()), 2)

    def test_multiple_queued_turns_keep_logical_history_order(self):
        api = ElysiaHTTPServer(self.system)
        self.system.sleep.state_machine.force("LIGHT_SLEEP")
        messages = ["第一条排队消息", "第二条排队消息"]
        acknowledgements = [
            api.handle_chat(message, "ordered-session", client_message_id=f"ordered-{index}")[1]
            for index, message in enumerate(messages)
        ]

        self.assertEqual(self.system.elysia.wake()["resumed_messages"], 2)
        items = api.handle_history(conversation_id="ordered-session")[1]["items"]
        self.assertEqual([item["role"] for item in items], ["user", "assistant"] * 2)
        self.assertEqual([items[0]["text"], items[2]["text"]], messages)
        for index, acknowledgement in enumerate(acknowledgements):
            assistant = self.harness.db.query_one(
                "SELECT conversation_id FROM conversation_records WHERE role = 'assistant' "
                "AND json_extract(metadata, '$.reply_to') = ?",
                (acknowledgement["message_id"],),
            )
            self.assertEqual(items[index * 2 + 1]["id"], assistant["conversation_id"])

    def test_repeated_forced_sleep_does_not_open_another_session(self):
        with patch.object(self.system.sleep, "_finish_sleep", return_value={"slept": True}):
            self.system.sleep.begin_sleep(minutes=10)
            original_session = self.system.sleep.session_id
            repeated = self.system.sleep.begin_sleep(minutes=10, force=True)

        self.assertFalse(repeated["slept"])
        self.assertEqual(self.system.sleep.session_id, original_session)
        sessions = self.harness.db.query(
            "SELECT session_id FROM sleep_sessions WHERE ended_at IS NULL"
        )
        self.assertEqual([row["session_id"] for row in sessions], [original_session])

    def test_search_disclosure_applies_to_both_transports(self):
        api = ElysiaHTTPServer(self.system)
        protected = self.harness.write_memory("银杏林私人原文", protection_level="protected")
        core = self.harness.write_memory("银杏林核心原文", protection_level="core")
        public = self.harness.write_memory("银杏林公开内容")
        _, http = api.handle_memories("银杏林")
        ws = api._ws_dispatch(json.dumps({"type": "memories", "query": "银杏林"}))["data"]
        for response in (http, ws):
            with self.subTest(response=response):
                results = {item["id"]: item for item in response["results"]}
                self.assertNotIn(core.id, results)
                self.assertEqual(results[protected.id], {
                    "id": protected.id,
                    "type": "user",
                    "summary": "存在一条用户记忆",
                    "granted_level": "A1",
                })
                self.assertEqual(results[public.id]["content"], public.content)
        with patch.object(self.system.blackbox, "record", return_value=None):
            self.assertFalse(api.handle_memories("银杏林")[1]["results"])

    def test_dream_listing_and_detail_enforce_privacy(self):
        sleep = self.system.sleep
        for privacy in ("D1", "D2", "D3"):
            sleep.store.save(make_dream(dream_id=privacy, privacy_level=privacy))
        self.assertEqual({item["dream_id"] for item in sleep.dreams()}, {"D1", "D2"})
        self.assertNotIn("scenes", sleep.get_dream("D1"))
        self.assertIn("scenes", sleep.get_dream("D2"))
        self.assertIsNone(sleep.get_dream("D3", requester_kind="user", level="A4"))
        self.assertIsNone(sleep.get_dream("D2", requester_kind="guardian"))
        self.assertIn("scenes", sleep.get_dream("D3", requester_kind="subject", level="A4"))

    def test_audit_verifies_visible_fields_without_encryption(self):
        blackbox = BlackboxManager(self.harness.db, None)
        event_id = blackbox.record("test", "tester", "摘要")
        self.assertTrue(blackbox.verify_integrity()["content_verified"])
        self.harness.db.execute(
            "UPDATE blackbox_events SET summary = ? WHERE event_id = ?", ("改动", event_id)
        )
        self.assertFalse(blackbox.verify_integrity()["ok"])

    def test_audit_verifies_legacy_encrypted_payload_and_checks_new_ciphertext(self):
        blackbox = self.system.blackbox
        event_id = blackbox.record("legacy", "tester", "旧记录", payload={"key": "value"})
        row = self.harness.db.query_one("SELECT * FROM blackbox_events WHERE event_id = ?", (event_id,))
        old_hash = hash_payload({
            "summary": "旧记录", "decision": None, "risk": "low", "evidence_refs": [],
            "result": None, "payload": {"key": "value"},
        })
        event_hash = compute_event_hash(
            row["prev_hash"], event_id, row["event_type"], row["actor"], old_hash,
            row["created_at"], row["rule_version"],
        )
        self.harness.db.execute(
            "UPDATE blackbox_events SET payload_hash = ?, event_hash = ? WHERE event_id = ?",
            (old_hash, event_hash, event_id),
        )
        new_id = blackbox.record("new", "tester", "新记录", payload={"key": "value"})
        self.assertTrue(blackbox.verify_integrity()["content_verified"])
        self.harness.db.execute(
            "UPDATE blackbox_events SET payload_encrypted = '' WHERE event_id = ?", (new_id,)
        )
        self.assertFalse(blackbox.verify_integrity()["ok"])

    def test_sadness_can_reach_low_mood_through_the_normal_update(self):
        state = self.system.emotion.apply_from_text("我很难过")
        self.assertEqual(state.dominant, "低落")
