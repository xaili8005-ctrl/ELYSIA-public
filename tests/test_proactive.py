"""主动交流权限闸与行为审计测试（手册 8.3/8.5）。

覆盖：时间段限制、每日上限、最短间隔、类型过滤、审计留痕（含被抑制提议）、
原因分类；权限策略只限制外部行为执行，不改写主体意愿本身。
"""
from __future__ import annotations

import unittest
from datetime import datetime

from action.action_manager import ProactiveAction
from tests.helpers import SystemHarness

EMOTION_CALM = {"dimensions": {"stress": 0.2}}
EMOTION_TENSE = {"dimensions": {"stress": 0.75}}
GOAL = [{"goal_id": "g1", "title": "整理雨天书单"}]


class ProactivePolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.proactive = self.harness.system.action.proactive
        self.proactive.enabled = True

    def tearDown(self) -> None:
        self.harness.close()

    def _at(self, hour: int, minute: int = 0, day: int = 13) -> datetime:
        return datetime(2026, 11, day, hour, minute, 0)

    def _act(self, now_dt: datetime, emotion=EMOTION_CALM, goals=None):
        return self.proactive.propose(emotion, goals or [], now_dt=now_dt)

    def test_kind_classification_from_context(self):
        # 有目标 → task_reminder；高压 → emotion；默认 → daily
        self.assertIn("目标", self._act(self._at(10), goals=GOAL))
        self.assertIn("紧绷", self._act(self._at(11, day=14), emotion=EMOTION_TENSE))
        self.assertIn("安静地运行", self._act(self._at(12, day=15)))

    def test_out_of_window_suppressed_with_audit(self):
        self.proactive.window = "09:00-22:00"
        message = self._act(self._at(23))
        self.assertIsNone(message, "允许时间段外不得主动交流")
        rows = self.proactive.recent_actions()
        self.assertTrue(rows)
        self.assertEqual(rows[0]["status"], "SUPPRESSED")
        self.assertIn("时间段", rows[0]["decision"], "抑制原因必须留痕")

    def test_cross_midnight_window_allows_late_night(self):
        self.proactive.window = "22:00-08:00"
        self.assertIsNotNone(self._act(self._at(23, day=13)))
        self.assertIsNotNone(self._act(self._at(7, day=14)))
        self.assertIsNone(self._act(self._at(12, day=15)))

    def test_daily_max_cap(self):
        self.proactive.min_interval_seconds = 0
        self.proactive.daily_max = 2
        # 同一天两次允许、第三次被抑制
        self.assertIsNotNone(self._act(self._at(9)))
        self.assertIsNotNone(self._act(self._at(10)))
        message = self._act(self._at(11))
        self.assertIsNone(message, "超过每日上限后抑制")
        rows = self.proactive.recent_actions(limit=3)
        self.assertEqual(
            rows[0]["decision"], "已达每日主动交流上限 2"
        )

    def test_min_interval_between_messages(self):
        self.proactive.min_interval_seconds = 3600
        self.assertIsNotNone(self._act(self._at(9)))
        suppressed = self._act(self._at(9, 30))
        self.assertIsNone(suppressed, "未达最短间隔时抑制")
        rows = self.proactive.recent_actions(limit=1)
        self.assertIn("最短间隔", rows[0]["decision"])
        # 隔天再试则通过
        self.assertIsNotNone(self._act(self._at(9, day=14)))

    def test_kind_filter_blocks_disallowed_type(self):
        self.proactive.allowed_kinds = ("daily",)
        message = self._act(self._at(9, day=13), goals=GOAL)
        self.assertIsNone(message, "task_reminder 未在允许清单，须抑制")
        rows = self.proactive.recent_actions(limit=1)
        self.assertIn("未在允许清单", rows[0]["decision"])

    def test_disabled_returns_none_without_audit(self):
        self.proactive.enabled = False
        self.assertIsNone(self._act(self._at(9)))
        self.assertEqual(self.proactive.recent_actions(), [],
                         "未启用时不产生审计噪声")

    def test_executed_rows_record_message_and_kind(self):
        message = self._act(self._at(9), goals=GOAL)
        rows = self.proactive.recent_actions()
        self.assertEqual(rows[0]["status"], "EXECUTED")
        self.assertEqual(rows[0]["kind"], "task_reminder")
        self.assertEqual(rows[0]["message"], message)
        self.assertIsNotNone(rows[0]["executed_at"])


if __name__ == "__main__":
    unittest.main()
