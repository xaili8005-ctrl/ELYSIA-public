"""学习环阶段 1 验收：缺口 → 入队 → 审议立项 全流程（docs/自主学习机制方案.md）。"""
from __future__ import annotations

import unittest

from tests.helpers import SystemHarness


class CuriosityLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia
        self.learning = self.harness.system.learning

    def tearDown(self) -> None:
        self.harness.close()

    # 信号通道 1：对话不确定性
    def test_uncertain_dialogue_enqueues_gap(self) -> None:
        self.elysia.chat("量子隧穿在室温下对宏观物体可见吗？")
        overview = self.elysia.learning_overview()
        self.assertGreaterEqual(len(overview["queue"]), 1, "不确定性对话应产生缺口")

    def test_normal_statement_does_not_enqueue(self) -> None:
        before = len(self.elysia.learning_overview()["queue"])
        self.elysia.chat("我最喜欢的颜色是蓝色。")
        after = len(self.elysia.learning_overview()["queue"])
        self.assertEqual(after, before, "确定性陈述不应产生缺口")

    # 入队去重与防循环衰减
    def test_duplicate_gap_decays_priority(self) -> None:
        first = self.learning.enqueue("相对论", reason="r1", source="dialogue_uncertainty")
        second = self.learning.enqueue("相对论", reason="r2", source="dialogue_uncertainty")
        self.assertTrue(first["decayed"] is False)
        self.assertTrue(second["decayed"] is True, "重复入队应触发衰减而非重复条目")
        overview = self.learning.overview()
        pending = [i for i in overview["queue"] if i["topic"] == "相对论"]
        self.assertEqual(len(pending), 1, "同主题只保留一条 PENDING")

    # 审议立项全流程
    def test_deliberate_creates_learning_goal(self) -> None:
        self.learning.enqueue("恒星生命周期", reason="对话中无法回答", source="dialogue_uncertainty")
        result = self.learning.deliberate()
        self.assertEqual(result["decision"], "ADOPTED")
        self.assertIn("我想学", result["narrative"])
        goal = self.harness.db.query_one(
            "SELECT * FROM goals WHERE goal_id = ?", (result["goal_id"],)
        )
        self.assertIsNotNone(goal)
        self.assertIn("恒星生命周期", goal["title"])

    def test_deliberate_empty_queue(self) -> None:
        result = self.learning.deliberate()
        self.assertEqual(result["decision"], "NO_CANDIDATE")

    # 预算门控（每日上限 3 > 并发上限 2，需先完成已有目标才能触达预算）
    def test_daily_budget_exhausted(self) -> None:
        from learning.curiosity import DAILY_LEARNING_LIMIT

        for i in range(DAILY_LEARNING_LIMIT):
            self.learning.enqueue(f"预算主题{i}", reason="r", source="gap_scan")
        for i in range(DAILY_LEARNING_LIMIT - 1):
            self.learning.deliberate()
        # 前两个目标已立项（并发=2 达上限）：把它们标记完成以释放并发位
        self.harness.db.execute(
            "UPDATE goals SET status = 'COMPLETED' WHERE title LIKE '学习：%'"
        )
        self.learning.deliberate()  # 第 3 个立项（并发位已释放）
        self.learning.enqueue("超额主题", reason="r", source="gap_scan")
        result = self.learning.deliberate()
        self.assertEqual(result["decision"], "BUDGET_EXHAUSTED")

    # 并发门控
    def test_concurrent_limit(self) -> None:
        self.learning.enqueue("并发主题A", reason="r", source="gap_scan")
        self.learning.enqueue("并发主题B", reason="r", source="gap_scan")
        self.learning.enqueue("并发主题C", reason="r", source="gap_scan")
        first = self.learning.deliberate()
        second = self.learning.deliberate()
        third = self.learning.deliberate()
        self.assertEqual(first["decision"], "ADOPTED")
        self.assertEqual(second["decision"], "ADOPTED")
        self.assertEqual(third["decision"], "CONCURRENT_LIMIT")

    # 情绪门控：压力过高暂停
    def test_high_stress_pauses_learning(self) -> None:
        self.learning.enqueue("高压主题", reason="r", source="gap_scan")
        # 直接施加高强度冲突情绪（绕过文本推断，聚焦门控逻辑）
        for _ in range(3):
            self.harness.system.emotion.apply_event("conflict", 1.5)
        self.assertGreaterEqual(
            float(self.harness.system.emotion.current().stress), 0.6
        )
        result = self.learning.deliberate()
        self.assertEqual(result["decision"], "PAUSED_STRESS")


if __name__ == "__main__":
    unittest.main()
