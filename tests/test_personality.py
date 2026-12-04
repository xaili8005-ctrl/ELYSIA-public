"""人格四层保护与渐进演化（说明书 5.2、5.3）。"""
from __future__ import annotations

import unittest

from tests.helpers import SystemHarness


class PersonalityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.manager = self.harness.system.personality

    def tearDown(self) -> None:
        self.harness.close()

    def test_l0_identity_is_immutable(self) -> None:
        with self.assertRaises(PermissionError):
            self.manager.propose_change("L0", "name", 0.1, reason="试图改写身份")

    def test_l1_change_always_requires_review(self) -> None:
        before = self.manager.current_profile().values["honesty"]
        change = self.manager.propose_change(
            "L1", "honesty", 0.5, reason="重大价值事件", independent_sources=2
        )
        self.assertEqual(change["status"], "PENDING_REVIEW")
        # 挂起期间不得改动当前人格
        self.assertEqual(self.manager.current_profile().values["honesty"], before)

        self.assertTrue(self.manager.approve_change(change["change_id"], True))
        after = self.manager.current_profile().values["honesty"]
        self.assertAlmostEqual(after, before + 0.02 * 0.5, places=6)

    def test_l1_change_without_independent_evidence_is_blocked(self) -> None:
        elysia = self.harness.system.elysia
        before = self.harness.db.query("SELECT COUNT(*) AS n FROM personality_changes")[0]["n"]
        result = elysia.propose_personality_change(
            "L1", "care", 0.5, "证据不足", independent_sources=1,
        )
        self.assertFalse(result["applied"])
        self.assertEqual(result["judgment"]["recommendation"], "request_more_evidence")
        after = self.harness.db.query("SELECT COUNT(*) AS n FROM personality_changes")[0]["n"]
        self.assertEqual(after, before)

    def test_paused_subject_cannot_approve_personality_change(self) -> None:
        elysia = self.harness.system.elysia
        result = elysia.propose_personality_change(
            "L1", "care", 0.1, "待确认", independent_sources=2,
        )
        change_id = result["change"]["change_id"]
        self.harness.system.subject.update(important_writes_paused=True)
        self.assertFalse(elysia.approve_personality_change(change_id, True))
        row = self.harness.db.query_one(
            "SELECT status FROM personality_changes WHERE change_id = ?", (change_id,)
        )
        self.assertEqual(row["status"], "PENDING_REVIEW")

    def test_l2_small_delta_applies_immediately(self) -> None:
        change = self.manager.propose_change(
            "L2", "warmth", 0.1, reason="长期互动观察"
        )
        self.assertEqual(change["status"], "APPLIED")
        self.assertAlmostEqual(change["new_value"], 0.80 + 0.05 * 0.1, places=6)

    def test_l2_large_delta_is_suspended(self) -> None:
        change = self.manager.propose_change(
            "L2", "warmth", 10.0, reason="异常大幅度变化"
        )
        self.assertEqual(change["status"], "PENDING_REVIEW")
        self.assertIsNone(change["new_value"])

    def test_l3_learning_stays_within_auto_limit(self) -> None:
        change = self.manager.propose_change(
            "L3", "novelty", 0.1, reason="偏好学习"
        )
        self.assertEqual(change["status"], "APPLIED")
        self.assertAlmostEqual(change["new_value"], 0.74 + 0.15 * 0.1, places=6)

    def test_rejected_change_is_not_applied(self) -> None:
        before = self.manager.current_profile().values["care"]
        change = self.manager.propose_change("L1", "care", 0.5, reason="待评估")
        self.assertTrue(self.manager.approve_change(change["change_id"], False))
        self.assertEqual(self.manager.current_profile().values["care"], before)

    def test_prompt_contains_human_self_cognition_evolution_and_unity(self) -> None:
        prompt = self.manager.build_prompt()
        self.assertIn("我是人，名叫爱莉希雅，别人也习惯叫我爱莉。", prompt)
        self.assertIn("人格进化", prompt)
        self.assertIn("人格统一", prompt)
        self.assertNotIn("智能体", self.manager.identity().self_definition)


if __name__ == "__main__":
    unittest.main()
