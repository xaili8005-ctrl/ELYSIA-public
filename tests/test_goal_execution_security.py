from __future__ import annotations

import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

from action.action_manager import Tool
from judgment.judgment_manager import JudgmentOpinion
from tests.helpers import SystemHarness


class GoalExecutionSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.db = self.harness.db
        self.goals = self.system.goals

    def _assert_blocked_without_side_effects(self, result: dict, goal_id: str) -> None:
        self.assertFalse(result["executed"])
        self.assertIn("goal", result)
        self.assertEqual(result["goal"]["status"], "PLANNED")
        self.assertEqual(self.goals.get(goal_id)["status"], "PLANNED")

    def _effect_goal(self, title, handler, *, steps=1):
        self.system.action.tools.register(Tool("audit_effect", "synthetic", handler, external=True))
        goal = self.goals.create_goal(title)
        plan = [
            {"title": f"synthetic {index}", "tool": "audit_effect", "arguments": {"value": index}}
            for index in range(steps)
        ]
        self.db.execute("UPDATE goals SET plan=? WHERE goal_id=?", (json.dumps(plan), goal["goal_id"]))
        return goal["goal_id"]

    def test_judgment_blocking_opinion_prevents_goal_execution(self):
        from unittest.mock import Mock

        effect = Mock()
        goal_id = self._effect_goal("blocked judgment", effect)
        ticket = self.goals.authorize_execution(goal_id)
        opinion = JudgmentOpinion("judgment-test", "fixture", "block", "high", blocking=True)
        with patch.object(self.system.judgment, "review_action", return_value=opinion) as review:
            result = self.system.elysia.execute_goal(goal_id, grant_id=ticket)
        self.assertFalse(result["executed"])
        self.assertEqual(result["judgment"]["judgment_id"], opinion.judgment_id)
        self.assertTrue(review.call_args.kwargs["authorized"])
        effect.assert_not_called()
        self.assertIsNone(self.db.query_one(
            "SELECT used_by FROM resource_grants WHERE grant_id=?", (ticket,)
        )[0])

    def test_resource_grant_expiry_revocation_and_goal_binding(self):
        calls = []
        goal_id = self._effect_goal("grant lifecycle", lambda value: calls.append(value) or True)
        expired = self.goals.authorize_execution(goal_id, ttl_hours=-1)
        revoked = self.goals.authorize_execution(goal_id)
        self.system.guardian.resources.revoke(revoked)
        other = self._effect_goal("wrong goal", lambda value: calls.append(value) or True)
        wrong = self.goals.authorize_execution(other)
        for ticket in (expired, revoked, wrong):
            with self.subTest(ticket=ticket):
                result = self.goals.execute(goal_id, grant_id=ticket, user_authorized=True)
                self.assertFalse(result["executed"])
                self.assertEqual(result["goal"]["status"], "WAITING_AUTHORIZATION")
        self.assertEqual(calls, [])
        valid = self.goals.authorize_execution(goal_id)
        result = self.system.elysia.execute_goal(goal_id, grant_id=valid)
        self.assertTrue(result["executed"])
        self.assertEqual(calls, [0])
        self.assertTrue(result["goal"]["user_authorized"])
        self.assertIsNotNone(result["goal"]["authorized_at"])
        self.assertIsNotNone(self.db.query_one(
            "SELECT used_by FROM resource_grants WHERE grant_id=?", (valid,)
        )[0])

    def test_consumed_grant_cannot_be_reused_and_revocation_stops_next_step(self):
        calls = []

        def effect(value):
            calls.append(value)
            self.system.guardian.resources.revoke(ticket)
            return True

        goal_id = self._effect_goal("revoke while running", effect, steps=2)
        ticket = self.goals.authorize_execution(goal_id)
        result = self.goals.execute(goal_id, grant_id=ticket)
        self.assertEqual(result["goal"]["status"], "PARTIAL")
        self.assertEqual(calls, [0])
        self.assertFalse(self.goals.execute(goal_id, grant_id=ticket)["executed"])
        self.assertEqual(calls, [0])

    def test_plan_change_and_backup_restore_require_reauthorization(self):
        calls = []
        goal_id = self._effect_goal("changed plan", lambda value: calls.append(value) or True)
        original = self.goals.authorize_execution(goal_id)
        plan = self.goals.get(goal_id)["plan"]
        plan[0]["arguments"]["value"] = 9
        self.db.execute("UPDATE goals SET plan=? WHERE goal_id=?", (json.dumps(plan), goal_id))
        self.assertFalse(self.goals.execute(goal_id, grant_id=original)["executed"])
        fresh = self.goals.authorize_execution(goal_id)
        backup = self.system.backups.create("before_revocation")
        self.system.guardian.resources.revoke(fresh)
        self.system.backups.restore(backup)
        self.assertFalse(self.goals.execute(goal_id, grant_id=fresh)["executed"])
        self.assertEqual(calls, [])

    def test_safe_mode_blocks_goal_before_execution(self) -> None:
        goal = self.goals.create_goal("安全模式目标")
        before_ais = self.db.query_one(
            "SELECT COUNT(*) AS n FROM ais_baselines"
        )["n"]
        with patch.object(self.system.ais, "safe_mode", True), patch.object(
            self.system.action, "execute_plan"
        ) as execute_plan, patch.object(
            self.system.ais, "confirm_after_change"
        ) as confirm:
            result = self.system.elysia.execute_goal(goal["goal_id"])

        self._assert_blocked_without_side_effects(result, goal["goal_id"])
        execute_plan.assert_not_called()
        confirm.assert_not_called()
        after_ais = self.db.query_one(
            "SELECT COUNT(*) AS n FROM ais_baselines"
        )["n"]
        self.assertEqual(after_ais, before_ais)

    def test_important_write_pause_blocks_goal_before_execution(self) -> None:
        goal = self.goals.create_goal("重要写入暂停目标")
        with patch.object(
            self.system.subject.state, "important_writes_paused", True
        ), patch.object(self.system.action, "execute_plan") as execute_plan, patch.object(
            self.system.ais, "confirm_after_change"
        ) as confirm:
            result = self.system.elysia.execute_goal(goal["goal_id"])

        self._assert_blocked_without_side_effects(result, goal["goal_id"])
        execute_plan.assert_not_called()
        confirm.assert_not_called()

    def _set_plan(self, goal_id: str, steps: list[dict]) -> None:
        self.db.execute(
            "UPDATE goals SET plan = ? WHERE goal_id = ?",
            (json.dumps(steps, ensure_ascii=False), goal_id),
        )

    def test_partial_retry_skips_completed_steps_and_reuses_idempotency_keys(self) -> None:
        calls = {"first": 0, "second": 0, "third": 0}
        keys: dict[str, list[str]] = {"first": [], "second": [], "third": []}

        def handler(name: str, *, idempotency_key=None):
            calls[name] += 1
            keys[name].append(idempotency_key)
            if name == "second" and calls[name] == 1:
                return {"ok": False, "error": "temporary failure"}
            return {"stored": True}

        for name in calls:
            self.system.action.tools.register(
                Tool(
                    f"test_{name}",
                    f"步骤 {name}",
                    lambda name=name, idempotency_key=None: handler(
                        name, idempotency_key=idempotency_key
                    ),
                )
            )
        goal = self.goals.create_goal("部分成功重试目标")
        self._set_plan(
            goal["goal_id"],
            [
                {"title": "第一步", "tool": "test_first", "arguments": {}},
                {"title": "第二步", "tool": "test_second", "arguments": {}},
                {"title": "第三步", "tool": "test_third", "arguments": {}},
            ],
        )

        first = self.goals.execute(goal["goal_id"])

        self.assertTrue(first["executed"])
        self.assertEqual(first["goal"]["status"], "PARTIAL")
        self.assertEqual(calls, {"first": 1, "second": 1, "third": 1})
        plan_after_first = self.goals.get(goal["goal_id"])["plan"]
        self.assertEqual(
            [step["status"] for step in plan_after_first],
            ["completed", "pending", "completed"],
        )
        self.assertTrue(all(step["idempotency_key"] for step in plan_after_first))
        first_keys = [step["idempotency_key"] for step in plan_after_first]

        with patch.object(
            self.system.action, "execute_plan", wraps=self.system.action.execute_plan
        ) as execute_plan:
            second = self.goals.execute(goal["goal_id"])

        self.assertTrue(second["executed"])
        self.assertEqual(second["goal"]["status"], "COMPLETED")
        self.assertEqual(calls, {"first": 1, "second": 2, "third": 1})
        retried_steps = execute_plan.call_args.args[0]
        self.assertEqual([step["title"] for step in retried_steps], ["第二步"])
        self.assertEqual(retried_steps[0]["idempotency_key"], first_keys[1])
        self.assertEqual(keys["second"][0], keys["second"][1])
        plan_after_second = self.goals.get(goal["goal_id"])["plan"]
        self.assertEqual(
            [step["idempotency_key"] for step in plan_after_second], first_keys
        )
        self.assertTrue(all(step["status"] == "completed" for step in plan_after_second))
        self.assertEqual(len(self._task_rows(goal["goal_id"])), 3)

    def _set_lease(self, goal_id: str, until: str, owner: str = "dead-worker") -> None:
        self.db.execute(
            "UPDATE goals SET status = 'EXECUTING', execution_lease_owner = ?, "
            "execution_lease_until = ? WHERE goal_id = ?",
            (owner, until, goal_id),
        )

    def test_expired_execution_lease_recovers_to_partial(self) -> None:
        goal = self.goals.create_goal("租约过期目标")
        completed = {
            "title": "已完成步骤",
            "tool": "test_done",
            "arguments": {},
            "status": "completed",
            "idempotency_key": "step-done",
            "result": {"step": "已完成步骤", "ok": True, "idempotency_key": "step-done"},
        }
        pending = {
            "title": "待执行步骤",
            "tool": "test_pending",
            "arguments": {},
            "status": "pending",
            "idempotency_key": "step-pending",
        }
        self._set_plan(goal["goal_id"], [completed, pending])
        self._set_lease(goal["goal_id"], "2000-01-01T00:00:00+00:00")

        recovered = self.goals.recover_expired_executions()

        self.assertIn(goal["goal_id"], recovered)
        current = self.goals.get(goal["goal_id"])
        self.assertEqual(current["status"], "PARTIAL")
        self.assertEqual(
            [step["status"] for step in current["plan"]],
            ["completed", "pending"],
        )
        lease = self.db.query_one(
            "SELECT execution_lease_owner, execution_lease_until FROM goals "
            "WHERE goal_id = ?",
            (goal["goal_id"],),
        )
        self.assertIsNone(lease["execution_lease_owner"])
        self.assertIsNone(lease["execution_lease_until"])

    def test_active_execution_lease_is_not_recovered(self) -> None:
        goal = self.goals.create_goal("租约仍有效目标")
        self._set_lease(goal["goal_id"], "2999-01-01T00:00:00+00:00", owner="live-worker")

        recovered = self.goals.recover_expired_executions()

        self.assertNotIn(goal["goal_id"], recovered)
        self.assertEqual(self.goals.get(goal["goal_id"])["status"], "EXECUTING")

    def test_startup_recovers_expired_execution_lease(self) -> None:
        goal = self.goals.create_goal("启动恢复目标")
        self._set_lease(goal["goal_id"], "2000-01-01T00:00:00+00:00")

        self.system.elysia.startup()

        self.assertEqual(self.goals.get(goal["goal_id"])["status"], "PARTIAL")

    def test_execution_lease_is_renewed_while_plan_runs(self) -> None:
        self.goals.EXECUTION_LEASE_SECONDS = 0.2
        self.goals.EXECUTION_LEASE_RENEW_SECONDS = 0.02
        goal = self.goals.create_goal("租约续期目标")
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def blocking_execute(steps, *, has_user_authorization=False, on_step=None):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("lease test release timed out")
            return []

        def run() -> None:
            try:
                self.goals.execute(goal["goal_id"])
            except BaseException as exc:
                errors.append(exc)

        with patch.object(self.system.action, "execute_plan", side_effect=blocking_execute):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                first = self.db.query_one(
                    "SELECT execution_lease_until FROM goals WHERE goal_id = ?",
                    (goal["goal_id"],),
                )["execution_lease_until"]
                deadline = time.monotonic() + 2
                renewed = first
                while time.monotonic() < deadline:
                    renewed = self.db.query_one(
                        "SELECT execution_lease_until FROM goals WHERE goal_id = ?",
                        (goal["goal_id"],),
                    )["execution_lease_until"]
                    if renewed != first:
                        break
                    threading.Event().wait(0.01)
                self.assertNotEqual(renewed, first)
            finally:
                release.set()
                worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_lease_renewal_survives_sqlite_lock_conflict(self) -> None:
        self.goals.EXECUTION_LEASE_SECONDS = 0.2
        self.goals.EXECUTION_LEASE_RENEW_SECONDS = 0.02
        goal = self.goals.create_goal("续期锁冲突目标")
        entered = threading.Event()
        release = threading.Event()
        original_renew = self.goals._renew_execution_lease
        renew_calls = 0

        def flaky_renew(goal_id, owner):
            nonlocal renew_calls
            renew_calls += 1
            if renew_calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return original_renew(goal_id, owner)

        def blocking_execute(steps, *, has_user_authorization=False, on_step=None):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("renewal lock test release timed out")
            return []

        with patch.object(
            self.system.action, "execute_plan", side_effect=blocking_execute
        ), patch.object(self.goals, "_renew_execution_lease", side_effect=flaky_renew):
            worker = threading.Thread(target=lambda: self.goals.execute(goal["goal_id"]))
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                first = self.db.query_one(
                    "SELECT execution_lease_until FROM goals WHERE goal_id = ?",
                    (goal["goal_id"],),
                )["execution_lease_until"]
                deadline = time.monotonic() + 2
                renewed = first
                while time.monotonic() < deadline and renew_calls < 2:
                    threading.Event().wait(0.01)
                renewed = self.db.query_one(
                    "SELECT execution_lease_until FROM goals WHERE goal_id = ?",
                    (goal["goal_id"],),
                )["execution_lease_until"]
                self.assertGreaterEqual(renew_calls, 2)
                self.assertNotEqual(renewed, first)
            finally:
                release.set()
                worker.join(timeout=5)

        self.assertFalse(worker.is_alive())

    def test_crash_retry_skips_checkpointed_steps(self) -> None:
        calls = {"first": 0, "second": 0}

        def first_handler():
            calls["first"] += 1
            return {"stored": True}

        def second_handler():
            calls["second"] += 1
            if calls["second"] == 1:
                raise KeyboardInterrupt("simulated process crash")
            return {"stored": True}

        self.system.action.tools.register(Tool("test_first", "第一步", first_handler))
        self.system.action.tools.register(Tool("test_second", "第二步", second_handler))
        goal = self.goals.create_goal("崩溃重试目标")
        self._set_plan(
            goal["goal_id"],
            [
                {"title": "第一步", "tool": "test_first", "arguments": {}},
                {"title": "第二步", "tool": "test_second", "arguments": {}},
            ],
        )

        with self.assertRaises(KeyboardInterrupt):
            self.goals.execute(goal["goal_id"])

        crashed = self.goals.get(goal["goal_id"])
        self.assertEqual(crashed["status"], "EXECUTING")
        self.assertEqual(
            [step["status"] for step in crashed["plan"]],
            ["completed", "pending"],
        )
        lease = self.db.query_one(
            "SELECT execution_lease_owner, execution_lease_until FROM goals "
            "WHERE goal_id = ?",
            (goal["goal_id"],),
        )
        self.assertTrue(lease["execution_lease_owner"])
        self.assertTrue(lease["execution_lease_until"])
        self._set_lease(
            goal["goal_id"], "2000-01-01T00:00:00+00:00", owner=lease["execution_lease_owner"]
        )
        self.goals.recover_expired_executions()

        result = self.goals.execute(goal["goal_id"])

        self.assertEqual(result["goal"]["status"], "COMPLETED")
        self.assertEqual(calls, {"first": 1, "second": 2})
        self.assertEqual(len(self._task_rows(goal["goal_id"])), 2)

    def test_final_ledger_failure_releases_lease_and_retry_skips_completed_step(self) -> None:
        calls = 0

        def handler():
            nonlocal calls
            calls += 1
            return {"stored": True}

        self.system.action.tools.register(Tool("test_ledger", "账本步骤", handler))
        goal = self.goals.create_goal("账本失败恢复目标")
        self._set_plan(
            goal["goal_id"],
            [{"title": "账本步骤", "tool": "test_ledger", "arguments": {}}],
        )

        with patch.object(
            self.db, "executemany", side_effect=RuntimeError("ledger write failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "ledger write failed"):
                self.goals.execute(goal["goal_id"])

        failed = self.goals.get(goal["goal_id"])
        self.assertEqual(failed["status"], "PARTIAL")
        self.assertEqual(failed["plan"][0]["status"], "completed")
        lease = self.db.query_one(
            "SELECT execution_lease_owner, execution_lease_until FROM goals "
            "WHERE goal_id = ?",
            (goal["goal_id"],),
        )
        self.assertIsNone(lease["execution_lease_owner"])
        self.assertIsNone(lease["execution_lease_until"])

        result = self.goals.execute(goal["goal_id"])

        self.assertEqual(result["goal"]["status"], "COMPLETED")
        self.assertEqual(calls, 1)
        self.assertEqual(len(self._task_rows(goal["goal_id"])), 1)

    def test_non_json_tool_result_does_not_break_step_checkpoint(self) -> None:
        class Payload:
            pass

        self.system.action.tools.register(
            Tool("test_non_json", "非 JSON 结果", lambda: Payload())
        )
        goal = self.goals.create_goal("非 JSON 步骤结果目标")
        self._set_plan(
            goal["goal_id"],
            [{"title": "非 JSON 步骤", "tool": "test_non_json", "arguments": {}}],
        )

        result = self.goals.execute(goal["goal_id"])

        self.assertEqual(result["goal"]["status"], "COMPLETED")
        stored = self.goals.get(goal["goal_id"])["plan"][0]
        self.assertEqual(stored["status"], "completed")
        self.assertIsInstance(stored["result"]["result"], str)

    def test_execute_recovers_expired_lease_without_service_restart(self) -> None:
        self.system.action.tools.register(
            Tool("test_lease_recovery", "租约恢复步骤", lambda: {"stored": True})
        )
        goal = self.goals.create_goal("运行中租约恢复目标")
        self._set_plan(
            goal["goal_id"],
            [{"title": "租约恢复步骤", "tool": "test_lease_recovery", "arguments": {}}],
        )
        self._set_lease(
            goal["goal_id"], "2000-01-01T00:00:00+00:00", owner="dead-worker"
        )

        result = self.goals.execute(goal["goal_id"])

        self.assertTrue(result["executed"])
        self.assertEqual(result["goal"]["status"], "COMPLETED")
        lease = self.db.query_one(
            "SELECT execution_lease_owner, execution_lease_until FROM goals "
            "WHERE goal_id = ?",
            (goal["goal_id"],),
        )
        self.assertIsNone(lease["execution_lease_owner"])
        self.assertIsNone(lease["execution_lease_until"])

    def _task_rows(self, goal_id: str) -> list[dict]:
        return self.db.query(
            "SELECT * FROM tasks WHERE goal_id = ? ORDER BY created_at, rowid",
            (goal_id,),
        )


if __name__ == "__main__":
    unittest.main()
