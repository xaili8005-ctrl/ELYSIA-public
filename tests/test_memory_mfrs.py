"""记忆写入、来源标记、强化与 MFRS 衰减（说明书 8、23 节）。"""
from __future__ import annotations

import unittest

from memory.memory_types import Lifecycle, MemoryCandidate, SourceType
from tests.helpers import SystemHarness


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.memory = self.harness.system.memory

    def tearDown(self) -> None:
        self.harness.close()

    def test_write_keeps_source_type_and_lifecycle(self) -> None:
        memory = self.harness.write_memory("我喜欢在雨天读书")
        self.assertEqual(memory.source_type, "USER_PROVIDED")
        self.assertEqual(memory.lifecycle, Lifecycle.ACTIVE.value)
        self.assertGreater(memory.retention_score, 0.0)

    def test_search_returns_written_memory(self) -> None:
        memory = self.harness.write_memory("我喜欢在雨天读书")
        results = self.memory.search("雨天读书")
        self.assertTrue(any(item.memory.id == memory.id for item in results))

    def test_unreferenced_external_source_is_downgraded_before_evidence_evaluation(self) -> None:
        memory = self.memory.write(MemoryCandidate(
            content="小白住在南京。",
            mem_type="user",
            source_type=SourceType.EXTERNAL_VERIFIED.value,
            source_ref=None,
            confidence=0.95,
        ))
        self.assertEqual(memory.source_type, SourceType.SYSTEM_INFERENCE.value)
        self.assertIn("source_downgraded", memory.tags)

        result = self.harness.system.cognition.analyze("小白住在哪里？")
        self.assertEqual(result.trust_state, "UNCERTAIN")
        self.assertEqual(
            [item.source_type for item in result.evidences],
            [SourceType.SYSTEM_INFERENCE.value],
        )

    def test_referenced_external_source_remains_verified(self) -> None:
        memory = self.memory.write(MemoryCandidate(
            content="小白住在南京。",
            mem_type="user",
            source_type=SourceType.EXTERNAL_VERIFIED.value,
            source_ref="official-record:1",
            confidence=0.95,
        ))
        self.assertEqual(memory.source_type, SourceType.EXTERNAL_VERIFIED.value)
        self.assertNotIn("source_downgraded", memory.tags)
        self.assertEqual(
            self.harness.system.cognition.analyze("小白住在哪里？").trust_state,
            "CONFIDENT",
        )

    def test_reinforcement_requires_independent_evidence(self) -> None:
        memory = self.harness.write_memory("我每天早晨会散步")
        ok, _ = self.memory.reinforce(memory.id, "evidence-1", independent=True)
        self.assertTrue(ok)
        level = self.memory.get(memory.id).reinforcement
        self.assertEqual(level, memory.reinforcement + 1)

        # 同一证据不能重复强化
        again, reason = self.memory.reinforce(
            memory.id, "evidence-1", independent=True
        )
        self.assertFalse(again)
        self.assertIn("重复", reason)

        # 同源重复不构成独立证据
        same_source, _ = self.memory.reinforce(
            memory.id, "evidence-2", independent=False
        )
        self.assertFalse(same_source)

    def test_protection_requires_subject_authorization(self) -> None:
        memory = self.harness.write_memory("这是我非常重要的一段经历")
        with self.assertRaises(PermissionError):
            self.memory.grant_protection(
                memory.id, "protected", authorized_by="user"
            )
        self.assertTrue(
            self.memory.grant_protection(
                memory.id, "protected", authorized_by="elysia"
            )
        )
        self.assertTrue(self.memory.get(memory.id).protected)

    def test_protected_memory_delete_is_refused_without_subject(self) -> None:
        memory = self.harness.write_memory("核心经历")
        self.memory.grant_protection(memory.id, "protected", authorized_by="elysia")
        result = self.memory.delete(
            memory.id, reason="普通模块尝试删除", authorized_by="memory_decay"
        )
        self.assertFalse(result["deleted"])
        self.assertNotEqual(self.memory.get(memory.id).lifecycle, "DELETED")

    def test_decay_tick_updates_retention_strength(self) -> None:
        memory = self.harness.write_memory("一条会自然衰减的记忆")
        tick = self.memory.decay_tick()
        self.assertIn("transitions", tick)
        updated = self.memory.get(memory.id)
        self.assertLessEqual(updated.retention_strength, 1.0)
        self.assertIsInstance(updated.retrieval_score, float)

    def test_duplicate_content_is_deduplicated(self) -> None:
        first = self.harness.write_memory("我喜欢在雨天读书")
        second = self.harness.write_memory("我喜欢在雨天读书")
        # 相同内容复用同一条记忆，不产生新条目
        self.assertEqual(first.id, second.id)
        total = self.harness.db.query_one(
            "SELECT COUNT(*) AS count FROM memories WHERE content = ?",
            ("我喜欢在雨天读书",),
        )
        self.assertEqual(total["count"], 1)

    def test_archived_duplicate_is_written_as_new_active_memory(self) -> None:
        content = "我喜欢在雨天读书"
        first = self.harness.write_memory(content)
        self.assertTrue(self.memory.archive(first.id, "测试归档"))

        second = self.memory.write(MemoryCandidate(
            content=content,
            mem_type="user",
            source_type=SourceType.USER_PROVIDED.value,
        ))
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.memory.get(first.id).lifecycle, Lifecycle.ARCHIVED.value)
        self.assertEqual(second.lifecycle, Lifecycle.ACTIVE.value)
        recalled = {item.memory.id for item in self.memory.search("雨天读书")}
        self.assertIn(second.id, recalled)
        self.assertNotIn(first.id, recalled)

    def test_archived_memory_is_not_used_for_new_conflicts(self) -> None:
        archived = self.harness.write_memory("用户喜欢白茶。")
        self.memory.archive(archived.id, "历史归档")

        self.assertEqual(self.memory.find_conflicts("用户不喜欢白茶。"), [])
        self.memory.write(MemoryCandidate(
            content="用户不喜欢白茶。",
            mem_type="user",
            source_type=SourceType.USER_PROVIDED.value,
        ))
        self.assertEqual(
            self.harness.db.query_one("SELECT COUNT(*) AS n FROM memory_conflicts")["n"],
            0,
        )

    def test_review_schedule_is_created(self) -> None:
        memory = self.harness.write_memory("需要定期复查的记忆")
        rows = self.harness.db.query(
            "SELECT * FROM memory_reviews WHERE memory_id = ?", (memory.id,)
        )
        self.assertGreater(len(rows), 0)


if __name__ == "__main__":
    unittest.main()
