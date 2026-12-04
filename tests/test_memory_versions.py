"""M03 记忆版本管理测试：evidence 字段、version 递增与修订历史可追溯。

覆盖（手册 2.5 / EXECUTION_PLAN T-03）：
- 写入时携带 evidence 引用并能原样读回
- 新记忆 version 从 1 开始
- 语义变更（保护等级 / 冲突确认降置信度）递增版本并留存旧值
- 修订历史可按版本查询，含旧值、依据与时间
- 完整删除路径递增版本但不保留原文（MSM 删除语义）
"""
from __future__ import annotations

import unittest

from memory.memory_types import MemoryCandidate
from tests.helpers import SystemHarness

# 与 test_conflict_separation 相同的可靠冲突配方（短句会被质量门槛过滤）
LEFT_FACT = "我喜欢崩坏3的剧情设定。"
RIGHT_FACT = "我不喜欢崩坏3的剧情设定。"


class MemoryVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.manager = self.harness.system.memory

    def tearDown(self) -> None:
        self.harness.close()

    def _write(self, content: str, **kwargs) -> str:
        return self.manager.write(MemoryCandidate(
            content=content,
            mem_type="user",
            source_type="USER_PROVIDED",
            summary=content,
            **kwargs,
        )).id

    def test_new_memory_starts_at_version_one_with_evidence(self):
        mid = self._write("我对花粉过敏", evidence=["mem-seed-1", "mem-seed-2"])
        memory = self.manager.get(mid)
        self.assertEqual(memory.version, 1)
        self.assertEqual(memory.evidence, ["mem-seed-1", "mem-seed-2"])
        public = memory.to_public_dict()
        self.assertEqual(public["version"], 1)
        self.assertEqual(public["evidence"], ["mem-seed-1", "mem-seed-2"])

    def test_protection_grant_bumps_version_and_snapshots_old_values(self):
        mid = self._write("我对花粉过敏")
        old_confidence = self.manager.get(mid).confidence
        self.manager.grant_protection(mid, "protected", authorized_by="elysia")
        updated = self.manager.get(mid)
        self.assertEqual(updated.version, 2)
        revisions = self.manager.revisions(mid)
        self.assertEqual(len(revisions), 1)
        snap = revisions[0]
        self.assertEqual(snap["version"], 1)
        self.assertEqual(snap["old_protection_level"], "normal")
        self.assertAlmostEqual(snap["old_confidence"], old_confidence)
        self.assertIn("保护等级提升", snap["reason"])
        self.assertEqual(snap["old_lifecycle"], "ACTIVE")

    def test_conflict_confirmation_bumps_version_with_reason(self):
        a = self._write(LEFT_FACT)
        b = self._write(RIGHT_FACT)
        rows = self.harness.db.query(
            "SELECT id FROM memory_conflicts "
            "WHERE source_memory_id IN (?, ?) OR target_memory_id IN (?, ?)",
            (a, b, a, b),
        )
        self.assertTrue(rows, "应登记冲突")
        conflict_id = rows[0]["id"]
        result = self.manager.resolve_conflict(
            conflict_id, "后者为新表述", "elysia", verified=True
        )
        self.assertEqual(result["status"], "CONFIRMED")
        for mid in (a, b):
            memory = self.manager.get(mid)
            self.assertEqual(memory.version, 2)
            reasons = [rev["reason"] for rev in self.manager.revisions(mid)]
            self.assertTrue(any("冲突" in r and "下调置信度" in r for r in reasons))

    def test_full_delete_bumps_version_without_storing_content(self):
        mid = self._write("我对花粉过敏")
        decision = self.harness.elysia.decide_memory_deletion(mid, "full_delete", "不再需要")
        self.assertTrue(decision["deleted"])
        revisions = self.manager.revisions(mid)
        self.assertEqual(len(revisions), 1)
        snap = revisions[0]
        self.assertEqual(snap["old_content"], "", "完整删除不得保留原文")
        self.assertEqual(snap["old_summary"], "")
        self.assertIn("完整删除", snap["reason"])

    def test_revisions_ordered_by_version_across_multiple_changes(self):
        mid = self._write("我对花粉过敏")
        self.manager.grant_protection(mid, "protected", authorized_by="elysia")
        self.manager.grant_protection(mid, "core", authorized_by="elysia")
        revisions = self.manager.revisions(mid)
        self.assertEqual([rev["version"] for rev in revisions], [1, 2])
        self.assertEqual(self.manager.get(mid).version, 3)

    def test_older_database_rows_default_to_version_one(self):
        # 直接注入一行旧结构数据（无 evidence/version 值），验证迁移列默认值
        self.harness.db.execute(
            """
            INSERT INTO memories
            (id, subject_id, mem_type, content, summary, source_type, confidence,
             importance, context_score, stability, personal, emotion, quality,
             usage_score, retention_strength, stability_multiplier, retention_score,
             retrieval_score, lifecycle, reinforcement, protection_level,
             privacy_level, tags, created_at, updated_at, access_count)
            VALUES ('mem-legacy', 'elysia', 'user', '旧数据', '旧数据',
                    'USER_PROVIDED', 0.6, 0.5, 0.5, 0.5, 0.5, 0.0, 0.5,
                    0.0, 1.0, 1.0, 0.0, 0.0, 'ACTIVE', 0, 'normal', 'normal',
                    '[]', '2026-01-01T00:00:00', '2026-01-01T00:00:00', 0)
            """
        )
        memory = self.manager.get("mem-legacy")
        self.assertEqual(memory.version, 1)
        self.assertEqual(memory.evidence, [])


if __name__ == "__main__":
    unittest.main()
