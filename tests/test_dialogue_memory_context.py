"""Regression checks through the same conversation entry point as the API."""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from core.system_coordinator import SystemCoordinator
from tests.helpers import SystemHarness


class DialogueMemoryContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system

    def say(self, text, session="default"):
        return self.system.conversation.handle_input(text, conversation_id=session)

    def test_non_assertions_remain_searchable_without_becoming_evidence(self):
        cases = [
            ("如果我不吃辣的话，就不会去那家店了", "HYPOTHESIS", "hypothesis"),
            ("我朋友说我不爱吃辣", "REPORTED", "reported"),
            ("好像我最近不太能吃辣了？", "USER_PROVIDED", "uncertain"),
            ("我没说过我讨厌辣", "USER_PROVIDED", "non_assertion"),
        ]
        for text, source, kind in cases:
            with self.subTest(kind=kind):
                result = self.say(text)
                memory, = result["memories_written"]
                self.assertEqual(memory["source_type"], source)
                self.assertIn(f"context:{kind}", memory["tags"])
                if kind == "reported":
                    self.assertEqual(memory["source_ref"], "conversation:reported_by:我朋友")
                if kind == "uncertain":
                    self.assertLess(memory["confidence"], 0.55)
                    self.assertEqual(result["trust_state"], "UNCERTAIN")
                evaluation = self.system.cognition.analyze(text)
                self.assertIn(memory["id"], {item["id"] for item in evaluation.memories})
                self.assertFalse(evaluation.evidences)
                self.assertFalse(evaluation.conflicts)

    def test_conditions_are_saved_separately(self):
        self.harness.write_memory("用户喜欢吃辣")
        result = self.say("火锅我吃辣，但早餐不吃辣")
        self.assertEqual(
            [(item["content"], item["tags"][-1]) for item in result["memories_written"]],
            [("火锅：吃辣", "condition:火锅"), ("早餐：不吃辣", "condition:早餐")],
        )
        self.assertFalse(self.harness.db.query("SELECT * FROM memory_conflicts"))

    def test_correction_only_applies_to_identified_statement_and_survives_restart(self):
        original, = self.say("我不吃辣", "a")["memories_written"]
        pending = self.say("刚才说错了，我其实是吃辣的", "b")
        wrong_session, = pending["memories_written"]
        self.assertIn("context:correction_pending", wrong_session["tags"])
        self.assertIn("这次没有改动原记录", pending["reply"])
        self.assertEqual(pending["trust_state"], "UNCERTAIN")
        self.assertEqual(self.system.memory.get(original["id"]).version, 1)

        with patch.object(self.system.model, "generate") as generate:
            applied = self.say("刚才说错了，我其实是吃辣的", "a")
        generate.assert_not_called()
        self.assertIn("更正已生效", applied["reply"])
        revised, = applied["memories_written"]
        self.assertIn("context:correction", revised["tags"])
        original_id = original["id"]
        self.system.shutdown()
        self.harness.system = self.system = SystemCoordinator(self.harness.settings)
        self.system.startup()

        previous = self.system.memory.get(original_id)
        self.assertEqual((previous.lifecycle, previous.version), ("ARCHIVED", 2))
        revision, = self.system.memory.revisions(original_id)
        self.assertEqual(revision["old_content"], "我不吃辣")
        self.assertTrue(any(
            row["relation_type"] == "corrects" and row["to_id"] == original_id
            for row in self.system.memory.related(revised["id"])
        ))
        recalled = {hit.memory.id for hit in self.system.memory.search("吃辣")}
        self.assertIn(revised["id"], recalled)
        self.assertNotIn(original_id, recalled)

    def test_correction_acknowledges_storage_failure_without_retracting_old_memory(self):
        original, = self.say("我不吃辣")["memories_written"]
        # A local write failure still rolls back the correction transaction.
        with patch.object(self.system.memory, "_write_dialogue_correction", side_effect=sqlite3.OperationalError):
            failed = self.say("刚才说错了，我其实是吃辣的")
        self.assertFalse(failed["memories_written"])
        self.assertIn("未能确认更正已保存", failed["reply"])
        self.assertEqual(failed["trust_state"], "UNCERTAIN")
        memory = self.system.memory.get(original["id"])
        self.assertEqual((memory.lifecycle, memory.version), ("ACTIVE", 1))

    def test_correction_with_unrelated_previous_turn_requires_clarification(self):
        original, = self.say("我喜欢喝咖啡")["memories_written"]
        result = self.say("刚才说错了，我其实是吃辣的")
        self.assertIn("context:correction_pending", result["memories_written"][0]["tags"])
        self.assertTrue(any("请确认" in note for note in result["notes"]))
        self.assertEqual(self.system.memory.get(original["id"]).version, 1)
