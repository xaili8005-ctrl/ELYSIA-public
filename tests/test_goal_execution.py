"""目标执行诚实性：状态防重、占位步骤不计成功、假经验不落库。"""
from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

from action.action_manager import Tool
from core.utils import json_dumps
from goals.goal_manager import Goal
from tests.helpers import SystemHarness


class GoalExecutionHonestyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.db = self.harness.db
        self.goals = self.system.goals

    def _set_plan(self, goal_id: str, steps: list[dict]) -> None:
        self.db.execute(
            "UPDATE goals SET plan = ? WHERE goal_id = ?",
            (json_dumps(steps), goal_id),
        )

    def _task_rows(self, goal_id: str) -> list[dict]:
        return self.db.query(
            "SELECT * FROM tasks WHERE goal_id = ? ORDER BY created_at, rowid",
            (goal_id,),
        )

    def _experience_count(self, title: str) -> int:
        row = self.db.query_one(
            "SELECT COUNT(*) AS n FROM memories WHERE summary = ?",
            (f"目标复盘：{title}",),
        )
        return int(row["n"])

    def _ais_baseline_count(self) -> int:
        return int(self.db.query_one("SELECT COUNT(*) AS n FROM ais_baselines")["n"])

    def _register_real_tool(self) -> None:
        self.system.action.tools.register(
            Tool("test_real_effect", "测试用真实效果工具", lambda: {"stored": True})
        )

    def test_completed_goal_cannot_be_executed_again(self) -> None:
        goal = self.goals.create_goal("已完成目标")
        self.db.execute(
            "UPDATE goals SET status = 'COMPLETED', progress = 1.0 WHERE goal_id = ?",
            (goal["goal_id"],),
        )
        before_tasks = len(self._task_rows(goal["goal_id"]))
        before_experience = self._experience_count(goal["title"])
        before_ais = self._ais_baseline_count()

        with patch.object(self.system.action, "execute_plan") as execute_plan, patch.object(
            self.system.ais, "confirm_after_change"
        ) as confirm:
            result = self.system.elysia.execute_goal(goal["goal_id"])

        self.assertFalse(result["executed"])
        self.assertIn("COMPLETED", result["reason"])
        execute_plan.assert_not_called()
        confirm.assert_not_called()
        self.assertEqual(len(self._task_rows(goal["goal_id"])), before_tasks)
        self.assertEqual(self._experience_count(goal["title"]), before_experience)
        self.assertEqual(self._ais_baseline_count(), before_ais)
        self.assertEqual(self.goals.get(goal["goal_id"])["status"], "COMPLETED")

    def test_paid_goal_authorization_is_persisted_and_rechecked(self) -> None:
        self._register_real_tool()
        step = {"title": "真实步骤", "tool": "test_real_effect", "arguments": {}}
        with patch.object(self.goals.planner, "plan", return_value=[step]):
            goal = self.goals.create_goal(
                "已授权付费目标", requires_payment=True, user_authorized=True,
            )
        self.assertTrue(goal["user_authorized"])
        self.assertIsNotNone(goal["authorized_at"])
        self.assertFalse(self.goals.execute(goal["goal_id"], grant_id="")["executed"])

        with patch.object(self.system.action, "execute_plan", wraps=self.system.action.execute_plan) as execute_plan:
            result = self.goals.execute(goal["goal_id"])

        self.assertTrue(result["executed"])
        self.assertTrue(result["goal"]["user_authorized"])
        self.assertTrue(execute_plan.call_args.kwargs["has_user_authorization"])

        unauthorized = self.goals.create_goal(
            "未授权付费目标", requires_payment=True, user_authorized=False,
        )
        self._set_plan(unauthorized["goal_id"], [step])
        # 即使数据库状态被改成 PLANNED，也必须按 requires_payment 重新检查授权。
        self.db.execute(
            "UPDATE goals SET status = 'PLANNED' WHERE goal_id = ?",
            (unauthorized["goal_id"],),
        )
        with patch.object(self.system.action, "execute_plan") as execute_plan:
            blocked = self.goals.execute(unauthorized["goal_id"])
        self.assertFalse(blocked["executed"])
        self.assertIn("授权", blocked["reason"])
        self.assertEqual(blocked["goal"]["status"], "WAITING_AUTHORIZATION")
        execute_plan.assert_not_called()

    def test_waiting_paid_goal_persists_new_authorization_before_execution(self) -> None:
        self._register_real_tool()
        goal = self.goals.create_goal(
            "待授权付费目标", requires_payment=True, user_authorized=False,
        )
        self._set_plan(
            goal["goal_id"],
            [{"title": "真实步骤", "tool": "test_real_effect", "arguments": {}}],
        )
        self.assertEqual(goal["status"], "WAITING_AUTHORIZATION")

        result = self.goals.execute(goal["goal_id"], user_authorized=True)

        self.assertTrue(result["executed"])
        self.assertEqual(result["goal"]["status"], "COMPLETED")
        self.assertTrue(result["goal"]["user_authorized"])
        self.assertIsNotNone(result["goal"]["authorized_at"])

    def test_planned_and_partial_goals_remain_executable(self) -> None:
        self._register_real_tool()
        step = {
            "title": "产生真实效果",
            "tool": "test_real_effect",
            "arguments": {},
        }
        for status in ("PLANNED", "PARTIAL"):
            with self.subTest(status=status):
                goal = self.goals.create_goal(f"可执行目标-{status}")
                self._set_plan(goal["goal_id"], [step])
                self.db.execute(
                    "UPDATE goals SET status = ? WHERE goal_id = ?",
                    (status, goal["goal_id"]),
                )

                result = self.goals.execute(goal["goal_id"])

                self.assertTrue(result["executed"])
                self.assertEqual(result["evaluation"]["successes"], 1)
                self.assertTrue(result["evaluation"]["complete"])
                self.assertEqual(result["goal"]["status"], "COMPLETED")

    def test_default_placeholder_plan_has_no_success_progress_or_experience(self) -> None:
        goal = self.goals.create_goal("占位目标")
        before_ais = self._ais_baseline_count()

        with patch.object(self.system.ais, "confirm_after_change") as confirm:
            result = self.system.elysia.execute_goal(goal["goal_id"])

        self.assertFalse(result["executed"])
        self.assertIn("没有产生真实执行结果", result["reason"])
        self.assertEqual(result["evaluation"]["successes"], 0)
        self.assertEqual(result["evaluation"]["total"], 2)
        self.assertEqual(result["evaluation"]["progress"], 0.0)
        self.assertFalse(result["evaluation"]["complete"])
        self.assertEqual(result["goal"]["status"], "PARTIAL")
        self.assertEqual(result["goal"]["progress"], 0.0)
        self.assertTrue(all(item["placeholder"] for item in result["results"]))
        self.assertTrue(all(not item["ok"] for item in result["results"]))
        self.assertEqual(
            [row["status"] for row in self._task_rows(goal["goal_id"])],
            ["FAILED", "FAILED"],
        )
        self.assertEqual(self._experience_count(goal["title"]), 0)
        self.assertEqual(self._ais_baseline_count(), before_ais)
        confirm.assert_not_called()

    def test_external_placeholder_is_not_success_even_when_authorized(self) -> None:
        goal = self.goals.create_goal("外部占位目标")
        self._set_plan(
            goal["goal_id"],
            [{
                "title": "发送外部消息",
                "tool": "send_external_message",
                "arguments": {"content": "测试"},
            }],
        )

        with patch.object(self.system.ais, "confirm_after_change") as confirm:
            result = self.system.elysia.execute_goal(goal["goal_id"], user_authorized=True)

        self.assertFalse(result["executed"])
        self.assertEqual(result["evaluation"]["successes"], 0)
        self.assertTrue(result["results"][0]["placeholder"])
        self.assertFalse(result["results"][0]["ok"])
        self.assertEqual(self._experience_count(goal["title"]), 0)
        confirm.assert_not_called()

    def test_mixed_plan_counts_only_real_success(self) -> None:
        self._register_real_tool()
        goal = self.goals.create_goal("混合真实与占位目标")
        self._set_plan(
            goal["goal_id"],
            [
                {
                    "title": "真实步骤",
                    "tool": "test_real_effect",
                    "arguments": {},
                },
                {
                    "title": "占位步骤",
                    "tool": "note_write",
                    "arguments": {"content": "不会真实写入"},
                },
            ],
        )
        before_ais = self._ais_baseline_count()

        result = self.system.elysia.execute_goal(goal["goal_id"])

        self.assertTrue(result["executed"])
        self.assertEqual(result["evaluation"]["successes"], 1)
        self.assertEqual(result["evaluation"]["total"], 2)
        self.assertEqual(result["evaluation"]["progress"], 0.5)
        self.assertFalse(result["evaluation"]["complete"])
        self.assertEqual(result["goal"]["status"], "PARTIAL")
        self.assertEqual(
            [row["status"] for row in self._task_rows(goal["goal_id"])],
            ["DONE", "FAILED"],
        )
        self.assertEqual(self._experience_count(goal["title"]), 1)
        self.assertEqual(self._ais_baseline_count(), before_ais + 1)

    def test_tool_failure_contracts_never_report_success(self) -> None:
        cases = [
            {"ok": False, "error": "handler failed"},
            {"success": False},
            {"sent": False},
            {"status": "failed"},
            False,
        ]
        for index, handler_result in enumerate(cases):
            with self.subTest(result=handler_result):
                name = f"test_failure_{index}"
                self.system.action.tools.register(
                    Tool(name, "失败契约测试", lambda result=handler_result: result)
                )
                outcome = self.system.action.executor.execute_step(
                    {"title": name, "tool": name, "arguments": {}}
                )
                self.assertFalse(outcome["ok"])
                self.assertIn("error", outcome)

    def test_failed_tool_result_is_recorded_as_failed_task(self) -> None:
        self.system.action.tools.register(
            Tool("test_explicit_failure", "明确失败工具", lambda: {"ok": False, "error": "no"})
        )
        goal = self.goals.create_goal("工具失败目标")
        self._set_plan(
            goal["goal_id"],
            [{"title": "失败步骤", "tool": "test_explicit_failure", "arguments": {}}],
        )

        result = self.goals.execute(goal["goal_id"])

        self.assertFalse(result["executed"])
        self.assertFalse(result["results"][0]["ok"])
        self.assertEqual(result["evaluation"]["successes"], 0)
        self.assertEqual([row["status"] for row in self._task_rows(goal["goal_id"])], ["FAILED"])
        self.assertEqual(self._experience_count(goal["title"]), 0)

    def test_concurrent_execute_uses_executing_claim_once(self) -> None:
        goal = self.goals.create_goal("并发执行目标")
        entered = threading.Event()
        release = threading.Event()
        calls: list[bool] = []

        def blocking_execute(steps, *, has_user_authorization=False, on_step=None):
            calls.append(has_user_authorization)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("测试执行未释放")
            return [{"step": "真实步骤", "ok": True, "placeholder": False}]

        outcomes: list[dict] = []
        with patch.object(self.system.action, "execute_plan", side_effect=blocking_execute):
            first = threading.Thread(target=lambda: outcomes.append(self.goals.execute(goal["goal_id"])))
            second = threading.Thread(target=lambda: outcomes.append(self.goals.execute(goal["goal_id"])))
            first.start()
            try:
                self.assertTrue(entered.wait(2))
                second.start()
                second.join(2)
                self.assertFalse(second.is_alive())
            finally:
                release.set()
                first.join(5)
                second.join(5)

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sum(bool(item["executed"]) for item in outcomes), 1)
        rejected = next(item for item in outcomes if not item["executed"])
        self.assertIn("EXECUTING", rejected["reason"])
        self.assertEqual(len(self._task_rows(goal["goal_id"])), 1)
        self.assertEqual(self.goals.get(goal["goal_id"])["status"], "COMPLETED")

    def test_evaluator_ignores_placeholder_even_if_ok_is_true(self) -> None:
        goal = self.goals.create_goal("评估防伪目标")
        row = self.db.query_one(
            "SELECT * FROM goals WHERE goal_id = ?", (goal["goal_id"],)
        )

        evaluation = self.goals.evaluator.evaluate(
            Goal.from_row(row),
            [
                {"ok": True, "placeholder": True},
                {"ok": True, "placeholder": False},
            ],
        )

        self.assertEqual(evaluation["successes"], 1)
        self.assertEqual(evaluation["progress"], 0.5)
        self.assertFalse(evaluation["complete"])


if __name__ == "__main__":
    unittest.main()
