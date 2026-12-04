"""M02 记忆矛盾检测——手册 2.5 九场景正式执行记录。

对应手册步骤 4-8：
  否定句 / 假设句 / 引用句 / 时间变化 / 观点变化 / 不同对象 / 不同条件
  （不确定表达、纠正表达已分别由 test_conflict_separation、
    test_learning_session.test_correction_degrades_memory_confidence 覆盖）

原则（手册 2.4）：不能把观点变化、偏好变化和事实矛盾混为一谈；
未验证冲突保持 PENDING，不直接认定事实矛盾。
"""
from __future__ import annotations

import unittest

from memory.memory_types import MemoryCandidate
from tests.helpers import SystemHarness

BASE = "崩坏3的剧情设定"


def _conflicts_of(harness, *memory_ids):
    ids = list(memory_ids)
    while len(ids) < 4:
        ids.append("__none__")
    params = (*ids, *ids)
    rows = harness.db.query(
        "SELECT id, status FROM memory_conflicts "
        "WHERE source_memory_id IN (?, ?, ?, ?) "
        "OR target_memory_id IN (?, ?, ?, ?)",
        params,
    )
    return [dict(r) for r in rows]


class M02ScenarioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia
        self.memory = self.harness.system.memory

    def tearDown(self) -> None:
        self.harness.close()

    def _seed(self, content: str):
        return self.memory.write(MemoryCandidate(
            content=content, mem_type="user",
            source_type="USER_PROVIDED", summary=content,
        )).id

    # ---- 手册 2.4 否定句：已由 conflict_regression 覆盖，此处回归 ----
    def test_scenario_1_negation_registers_pending_conflict(self):
        a = self._seed(f"我喜欢{BASE}。")
        b = self._seed(f"我不喜欢{BASE}。")
        rows = _conflicts_of(self.harness, a, b)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["status"], "PENDING")

    # ---- 手册 2.4 假设句：不得把假设存成事实断言，也不与既有事实误冲突 ----
    def test_scenario_2_hypothesis_not_stored_as_fact(self):
        a = self._seed(f"我不喜欢{BASE}。")
        # 假设句：若语境成立才成立的断言，主体归属是"如果"分支
        result = self.harness.system.conversation.handle_input(
            f"如果{BASE}出了第二季，我可能会喜欢的。"
        )
        # 假设句中包含与旧记忆相反的语义（可能会喜欢 vs 不喜欢），
        # 但它是条件句，不应直接登记为事实矛盾
        rows = _conflicts_of(self.harness, a)
        if rows:  # 允许 PENDING（供核查），但不得 CONFIRMED
            for row in rows:
                self.assertEqual(row["status"], "PENDING",
                                 "假设句不得直接判定为已验证矛盾")
        # 假设句不得作为高置信事实写入（写成原话含"如果"语境，或完全不写）
        facts = self.harness.db.query(
            "SELECT * FROM memories WHERE content LIKE '%第二季%' "
            "AND lifecycle != 'DELETED'"
        )
        for row in facts:
            self.assertIn("如果", row["content"],
                          "假设句必须保留条件语境，不得改写为事实断言")

    # ---- 手册 2.4 引用句：引用者与事实主体不得混淆 ----
    def test_scenario_3_quoted_subject_not_confused(self):
        a = self._seed(f"我不喜欢{BASE}。")  # 主体：用户（爱莉希雅的用户）
        # 引用句：转述他人的喜好，主体是小明不是用户
        result = self.harness.system.conversation.handle_input(
            f"小明说他喜欢{BASE}。"
        )
        # 不同主体的引用与用户本人的陈述不构成矛盾
        rows = _conflicts_of(self.harness, a)
        if rows:
            for row in rows:
                self.assertEqual(row["status"], "PENDING",
                                 "引用他人言论不得直接判定为用户事实矛盾")

    # ---- 手册 2.4 时间变化：以前喜欢、现在不喜欢 → 保留变化，不误判 ----
    def test_scenario_4_time_change_preserved_not_confused(self):
        a = self._seed(f"我喜欢{BASE}。")
        result = self.harness.system.conversation.handle_input(
            f"以前我喜欢{BASE}，不过现在不喜欢了。"
        )
        rows = _conflicts_of(self.harness, a)
        if rows:
            for row in rows:
                self.assertEqual(row["status"], "PENDING",
                                 "时间变化不得直接判定为事实矛盾")
        # 时间语境必须保留在新记录中（若写入）
        new_rows = self.harness.db.query(
            "SELECT * FROM memories WHERE content LIKE '%现在不喜欢%' "
            "AND lifecycle != 'DELETED'"
        )
        for row in new_rows:
            self.assertIn("现在", row["content"],
                          "时间变化必须保留时间语境")

    # ---- 手册 2.4 观点变化：观点≠事实，不得直接 CONFIRMED ----
    def test_scenario_5_opinion_change_is_not_fact_conflict(self):
        a = self._seed(f"我认为{BASE}非常精彩。")
        result = self.harness.system.conversation.handle_input(
            f"现在我觉得{BASE}其实一般般，没有当初想的那么好。"
        )
        rows = _conflicts_of(self.harness, a)
        if rows:
            for row in rows:
                self.assertEqual(row["status"], "PENDING",
                                 "观点变化不得直接判定为事实矛盾")

    # ---- 手册 2.4 不同对象：谈论对象不同 → 不冲突 ----
    def test_scenario_6_different_subjects_no_conflict(self):
        a = self._seed("我喜欢原神的美术风格。")
        b = self._seed("我不喜欢崩坏星穹铁道的美术风格。")
        rows = _conflicts_of(self.harness, a, b)
        self.assertFalse(rows, "不同对象的两句话不构成矛盾")

    # ---- 手册 2.4 不同条件：条件不同结论不同 → 不冲突 ----
    def test_scenario_7_different_conditions_no_conflict(self):
        a = self._seed("在安静的房间里我能长时间专注。")
        b = self._seed("在嘈杂的地铁里我完全无法专注。")
        rows = _conflicts_of(self.harness, a, b)
        self.assertFalse(rows, "不同条件下的相反结论不构成矛盾")


if __name__ == "__main__":
    unittest.main()
