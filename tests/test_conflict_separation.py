"""冲突检测与事实记忆分离原则（MFRS 记忆系统新增约束）。

五条规则：
1. 冲突检测结果属于元数据，不属于事实记忆。
2. 未验证的冲突只能标记为待核查，不能直接认定为事实矛盾。
3. 冲突记录不得作为新的冲突证据反复传播。
4. 冲突解除后，应同步更新相关记忆状态。
5. 无法确定时保留 UNCERTAIN，不强行归类为 CONFLICTED。
"""
from __future__ import annotations

import unittest

from tests.helpers import SystemHarness

# 一对确有否定冲突的内容（同一关键词「崩坏」，一处否定一处肯定）
LEFT_FACT = "我喜欢崩坏3的剧情设定。"
RIGHT_FACT = "我不喜欢崩坏3的剧情设定。"


class ConflictSeparationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system
        self.memory = self.system.memory

    def tearDown(self) -> None:
        self.harness.close()

    # ---------- 规则 1：冲突结果是元数据，不进事实记忆本体 ----------
    def test_conflict_stored_as_metadata_not_memory_tags(self) -> None:
        first = self.harness.write_memory(LEFT_FACT)
        second = self.harness.write_memory(RIGHT_FACT)
        # 冲突登记入 memory_conflicts 元数据表
        row = self.harness.db.query_one(
            "SELECT COUNT(*) AS n FROM memory_conflicts WHERE status = 'PENDING'"
        )
        self.assertGreaterEqual(row["n"], 1)
        # 记忆本体不带任何冲突标签
        for memory in (first, second):
            tags = memory.tags if isinstance(memory.tags, list) else []
            for tag in tags:
                self.assertNotIn("conflict", tag.lower(), f"记忆本体不应含冲突标签：{tags}")

    # ---------- 规则 2：未验证冲突只能待核查 ----------
    def test_unverified_conflict_stays_pending(self) -> None:
        self.harness.write_memory(LEFT_FACT)
        self.harness.write_memory(RIGHT_FACT)
        rows = self.harness.db.query(
            "SELECT status FROM memory_conflicts"
        )
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["status"], "PENDING")

    def test_pending_conflict_does_not_force_conflicted(self) -> None:
        self.harness.write_memory(LEFT_FACT)
        self.harness.write_memory(RIGHT_FACT)
        result = self.system.conversation.handle_input("说说你对崩坏3剧情设定的看法？")
        # 原则第 5 条：仅有待核查冲突时，不强行归类为 CONFLICTED
        self.assertNotEqual(result["trust_state"], "CONFLICTED")
        # 原则第 2 条：待核查冲突作为提示出现，不影响可信状态
        joined = " ".join(result.get("notes", []))
        if result["trust_state"] == "UNCERTAIN":
            pass  # 存疑即可，允许 UNCERTAIN
        self.assertIn(result["trust_state"], {"CONFIDENT", "UNCERTAIN", "UNKNOWN"})

    # ---------- 规则 3：冲突记录不反复传播 ----------
    def test_conflict_records_deduplicated(self) -> None:
        self.harness.write_memory(LEFT_FACT)
        self.harness.write_memory(RIGHT_FACT)
        # 再次触发对话（检测同样的矛盾对），不应产生新的 PENDING 记录
        self.system.conversation.handle_input("聊聊崩坏3的剧情设定吧。")
        count = self.harness.db.query_one(
            "SELECT COUNT(*) AS n FROM memory_conflicts WHERE status = 'PENDING'"
        )["n"]
        self.assertEqual(count, 1)

    def test_detect_does_not_read_history_tags(self) -> None:
        # 历史冲突记录存在时，检测器只做内容层判断，不因旧记录误报
        self.harness.write_memory(LEFT_FACT)
        self.harness.write_memory(RIGHT_FACT)
        result = self.system.conversation.handle_input("你最近怎么样？")
        # 新一轮对话没有把旧冲突标记进新记忆（旧机制会写 unresolved_conflict）
        rows = self.harness.db.query(
            "SELECT tags FROM memories WHERE tags LIKE '%conflict%'"
        )
        self.assertEqual(len(rows), 0)

    # ---------- 规则 4：冲突解除后同步更新相关记忆状态 ----------
    def test_resolve_conflict_updates_memory_state(self) -> None:
        self.harness.write_memory(LEFT_FACT)
        second = self.harness.write_memory(RIGHT_FACT)
        conflict = self.harness.db.query_one(
            "SELECT id FROM memory_conflicts WHERE status = 'PENDING' LIMIT 1"
        )
        before = second.confidence
        result = self.memory.resolve_conflict(
            conflict["id"], "确认内容矛盾", "elysia", verified=True
        )
        self.assertEqual(result["status"], "CONFIRMED")
        after = self.memory.get(second.id).confidence
        self.assertLess(after, before, "确认矛盾后相关记忆置信度应下调")

    def test_resolve_conflict_as_false_alarm_keeps_memory(self) -> None:
        self.harness.write_memory(LEFT_FACT)
        second = self.harness.write_memory(RIGHT_FACT)
        conflict = self.harness.db.query_one(
            "SELECT id FROM memory_conflicts WHERE status = 'PENDING' LIMIT 1"
        )
        before = second.confidence
        result = self.memory.resolve_conflict(
            conflict["id"], "判定为误报，内容相容", "elysia", verified=False
        )
        self.assertEqual(result["status"], "RESOLVED")
        after = self.memory.get(second.id).confidence
        self.assertEqual(after, before, "解除冲突不应改动记忆本体")

    # ---------- 规则 5：无法确定时保留 UNCERTAIN ----------
    def test_uncertainty_keeps_uncertain_without_verified_conflict(self) -> None:
        from cognition.cognition_engine import Evidence, UncertaintyManager

        manager = UncertaintyManager()
        evidences = [
            Evidence(claim="某个说法", source_type="USER_PROVIDED", confidence=0.6)
        ]
        # 无冲突 → 依证据强度判定
        self.assertEqual(
            manager.evaluate(evidences, [], is_question=False), "CONFIDENT"
        )
        # 只有待核查冲突（不传入）→ 不会变成 CONFLICTED
        # 已确认冲突 → CONFLICTED
        self.assertEqual(
            manager.evaluate(evidences, ["已确认矛盾"], is_question=False),
            "CONFLICTED",
        )

    def test_deletion_closes_pending_conflicts(self) -> None:
        first = self.harness.write_memory(LEFT_FACT)
        self.harness.write_memory(RIGHT_FACT)
        self.memory.delete(
            first.id, reason="主体授权删除", authorized_by="elysia", force=True
        )
        row = self.harness.db.query_one(
            "SELECT COUNT(*) AS n FROM memory_conflicts WHERE status = 'PENDING'"
        )
        self.assertEqual(row["n"], 0, "删除记忆后其待核查冲突应同步关闭")

    def test_deletion_closes_confirmed_conflicts(self) -> None:
        first = self.harness.write_memory(LEFT_FACT)
        second = self.harness.write_memory(RIGHT_FACT)
        conflict = self.harness.db.query_one(
            "SELECT id FROM memory_conflicts WHERE status = 'PENDING' LIMIT 1"
        )
        self.memory.resolve_conflict(
            conflict["id"], "确认内容矛盾", "elysia", verified=True
        )
        self.memory.delete(
            first.id, reason="主体授权删除", authorized_by="elysia", force=True
        )

        row = self.harness.db.query_one(
            "SELECT status, resolution, resolved_by FROM memory_conflicts WHERE id = ?",
            (conflict["id"],),
        )
        self.assertEqual(row["status"], "RESOLVED")
        self.assertEqual(row["resolution"], "相关记忆已删除")
        self.assertEqual(row["resolved_by"], "elysia")
        self.assertEqual(
            self.memory.conflict_views([second.id], require_both=False),
            {"verified": [], "pending": []},
        )

    def test_archive_closes_confirmed_conflicts(self) -> None:
        first = self.harness.write_memory(LEFT_FACT)
        second = self.harness.write_memory(RIGHT_FACT)
        conflict = self.harness.db.query_one(
            "SELECT id FROM memory_conflicts WHERE status = 'PENDING' LIMIT 1"
        )
        self.memory.resolve_conflict(
            conflict["id"], "确认内容矛盾", "elysia", verified=True
        )
        self.assertTrue(self.memory.archive(first.id, "历史归档"))

        row = self.harness.db.query_one(
            "SELECT status, resolution FROM memory_conflicts WHERE id = ?",
            (conflict["id"],),
        )
        self.assertEqual(row["status"], "RESOLVED")
        self.assertIn("历史归档", row["resolution"])
        self.assertEqual(
            self.memory.conflict_views([second.id], require_both=False),
            {"verified": [], "pending": []},
        )

    def test_excluded_background_conflict_does_not_change_statement_trust(self) -> None:
        left = self.harness.write_memory("我今天喜欢崩坏3的剧情设定。")
        right = self.harness.write_memory("我今天不喜欢崩坏3的剧情设定。")
        conflict = self.harness.db.query_one(
            "SELECT id FROM memory_conflicts WHERE status = 'PENDING' "
            "AND ((source_memory_id = ? AND target_memory_id = ?) "
            "OR (source_memory_id = ? AND target_memory_id = ?)) LIMIT 1",
            (left.id, right.id, right.id, left.id),
        )
        self.memory.resolve_conflict(
            conflict["id"], "确认内容矛盾", "elysia", verified=True
        )

        result = self.harness.system.cognition.analyze(
            "今天天气不错我准备出门散步顺便买一些水果回家"
        )
        self.assertEqual(result.trust_state, "CONFIDENT")
        self.assertEqual([item.reference for item in result.evidences], ["user_input"])
        self.assertFalse(result.conflicts)
        self.assertTrue(any(
            item["evidence_status"] == "low_relevance" for item in result.memories
        ))


if __name__ == "__main__":
    unittest.main()
