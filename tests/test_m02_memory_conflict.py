"""M02 记忆矛盾检测（手册第二阶段 2.5）。

覆盖手册 M02 具体测试步骤 1--10：
1. 准备旧记忆
2. 真正矛盾 → 识别冲突
3. 否定句不误判
4. 假设句不被当作事实
5. 引用句不混淆引用者与事实主体
6. 观点变化保留时间维度
7. 不同条件下的陈述不错误合并
8. 数据库原始记录、来源、冲突状态、处理结果可查
9. 重启后记忆与冲突状态稳定
10. 否定语境误判链不再复现
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.utils import contradict_by_negation
from tests.helpers import SystemHarness, make_settings

OLD_MEMORY = "我喜欢崩坏3的剧情设定。"
CONTRADICTORY = "我不喜欢崩坏3的剧情设定。"
QUERY = "说说你对崩坏3剧情设定的看法？"


class M02ContradictionUnitTests(unittest.TestCase):
    """内容层：contradict_by_negation 对各类句式的判定。"""

    def test_true_contradiction_detected(self) -> None:
        # 步骤 2：真正矛盾应被识别
        self.assertTrue(contradict_by_negation(OLD_MEMORY, CONTRADICTORY))

    def test_negation_about_different_topic_not_conflict(self) -> None:
        # 步骤 3：否定句谈论不同对象，不应误判为矛盾
        self.assertFalse(
            contradict_by_negation("我没有去过北京。", "我去过上海。")
        )

    def test_hypothetical_not_treated_as_fact(self) -> None:
        # 步骤 4：假设句（如果...）不应与事实陈述矛盾
        self.assertFalse(
            contradict_by_negation("如果我做了那件事。", "我没做那件事。")
        )

    def test_quote_not_confused_with_fact(self) -> None:
        # 步骤 5：引用句（他说...）不应被当作主体的事实断言
        self.assertFalse(
            contradict_by_negation("他说我做过那件事。", "我没做过那件事。")
        )

    def test_opinion_change_over_time_not_internal_conflict(self) -> None:
        # 步骤 6：观点变化（以前...现在...）不应被判为自我矛盾
        self.assertFalse(
            contradict_by_negation(
                "我以前喜欢崩坏3，现在不喜欢了。",
                "我现在不喜欢崩坏3。",
            )
        )

    def test_different_conditions_not_merged(self) -> None:
        # 步骤 7：不同条件下的陈述（在学校 vs 在家里）不应合并为矛盾
        self.assertFalse(
            contradict_by_negation(
                "我在学校喜欢安静。",
                "我在家里喜欢热闹。",
            )
        )

    def test_negation_misjudgment_chain_no_longer_fires(self) -> None:
        # 步骤 10：否定语境误判链——相容内容不得误报
        self.assertFalse(
            contradict_by_negation("她来自崩坏3。", "你不必扮演崩坏3的角色。")
        )
        self.assertFalse(
            contradict_by_negation("我喜欢崩坏3的剧情。", "你不觉得崩坏3的剧情很长吗？")
        )


class M02ContradictionIntegrationTests(unittest.TestCase):
    """端到端：记忆入库后的冲突登记与数据库记录。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system

    def tearDown(self) -> None:
        self.harness.close()

    def _conflict_count(self, status: str | None = None) -> int:
        if status:
            row = self.harness.db.query_one(
                "SELECT COUNT(*) AS n FROM memory_conflicts WHERE status = ?",
                (status,),
            )
        else:
            row = self.harness.db.query_one(
                "SELECT COUNT(*) AS n FROM memory_conflicts"
            )
        return row["n"]

    def test_true_contradiction_registers_pending(self) -> None:
        # 步骤 1+2+8：旧记忆 + 矛盾新内容 → 登记 PENDING 冲突
        self.harness.write_memory(OLD_MEMORY)
        self.harness.write_memory(CONTRADICTORY)
        self.system.conversation.handle_input(QUERY)
        self.assertGreaterEqual(
            self._conflict_count("PENDING"), 1, "真正矛盾应登记待核查冲突"
        )

    def test_memory_records_preserve_source_and_content(self) -> None:
        # 步骤 8：数据库中原始记录、来源、状态可查
        self.harness.write_memory(OLD_MEMORY, source_type="USER_PROVIDED")
        self.harness.write_memory(CONTRADICTORY, source_type="USER_PROVIDED")
        self.system.conversation.handle_input(QUERY)
        rows = self.harness.db.query(
            "SELECT content, source_type, lifecycle FROM memories "
            "WHERE mem_type = 'user' ORDER BY created_at"
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["content"], OLD_MEMORY)
        self.assertEqual(rows[1]["content"], CONTRADICTORY)
        self.assertEqual(rows[0]["source_type"], "USER_PROVIDED")
        self.assertEqual(rows[1]["source_type"], "USER_PROVIDED")
        # 冲突记录的来源与目标记忆可追溯
        conflict = self.harness.db.query_one(
            "SELECT source_memory_id, target_memory_id, reason, status "
            "FROM memory_conflicts LIMIT 1"
        )
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict["status"], "PENDING")
        self.assertIn("矛盾", conflict["reason"])

    def test_negation_about_different_topic_no_conflict(self) -> None:
        # 步骤 3：否定句谈论不同对象 → 不登记冲突
        self.harness.write_memory("我没有去过北京。")
        self.harness.write_memory("我去过上海。")
        self.system.conversation.handle_input("你去过哪些城市？")
        self.assertEqual(
            self._conflict_count(), 0, "不同对象的否定句不应登记冲突"
        )

    def test_hypothetical_not_registered_as_conflict(self) -> None:
        # 步骤 4：假设句不被当作事实 → 不登记冲突
        self.harness.write_memory("如果我做了那件事，后果会很严重。")
        self.harness.write_memory("我没做那件事。")
        self.system.conversation.handle_input("那件事是谁做的？")
        self.assertEqual(
            self._conflict_count(), 0, "假设句不应与事实陈述登记冲突"
        )

    def test_quote_not_registered_as_conflict(self) -> None:
        # 步骤 5：引用句不混淆引用者与事实主体 → 不登记冲突
        self.harness.write_memory("他说我做过那件事。")
        self.harness.write_memory("我没做过那件事。")
        self.system.conversation.handle_input("那件事是谁做的？")
        self.assertEqual(
            self._conflict_count(), 0, "引用句不应与事实陈述登记冲突"
        )


class M02RestartStabilityTests(unittest.TestCase):
    """步骤 9：重启后记忆与冲突状态稳定。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.settings = make_settings(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _open(self):
        from core.system_coordinator import SystemCoordinator

        self.settings.ensure_dirs()
        system = SystemCoordinator(self.settings)
        system.startup()
        return system

    def test_memories_and_conflicts_survive_restart(self) -> None:
        from memory.memory_types import MemoryCandidate

        # 第一次会话：写入矛盾记忆并触发检测
        system = self._open()
        try:
            system.memory.write(
                MemoryCandidate(
                    content=OLD_MEMORY, mem_type="user",
                    source_type="USER_PROVIDED", summary=OLD_MEMORY,
                )
            )
            system.memory.write(
                MemoryCandidate(
                    content=CONTRADICTORY, mem_type="user",
                    source_type="USER_PROVIDED", summary=CONTRADICTORY,
                )
            )
            system.conversation.handle_input(QUERY)
        finally:
            system.shutdown()

        # 重启：验证记忆和冲突状态仍然存在
        system = self._open()
        try:
            memories = system.db.query(
                "SELECT content FROM memories WHERE mem_type = 'user' "
                "ORDER BY created_at"
            )
            self.assertEqual(len(memories), 2)
            self.assertEqual(memories[0]["content"], OLD_MEMORY)
            self.assertEqual(memories[1]["content"], CONTRADICTORY)

            conflicts = system.db.query(
                "SELECT status FROM memory_conflicts"
            )
            self.assertGreaterEqual(len(conflicts), 1)
            self.assertEqual(conflicts[0]["status"], "PENDING")
        finally:
            system.shutdown()


if __name__ == "__main__":
    unittest.main()
