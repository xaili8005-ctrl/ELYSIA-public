"""Unit & integration tests for Phase 5 autonomous runtime & policy modules (5A / 5B / 5C)."""
from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.event_bus import EventBus
from runtime.continuous_monitor import ContinuousRuntimeMonitor, MonitorThresholds
from runtime.policy_optimizer import (
    CanaryPolicyRouter,
    ConstrainedThresholdOptimizer,
    FeedbackEpisode,
    ImmutableSafetyEnvelope,
    PolicyEnvelopeViolationError,
    ProactivePolicyParams,
    TemporalLeakageError,
    temporal_train_eval_split,
)
from runtime.unified_scheduler import (
    BudgetPolicy,
    CancelToken,
    PrivilegeEscalationError,
    TaskExecutionResult,
    UnifiedAutonomousScheduler,
)
from scripts.evaluate_phase5_autonomy import run_phase5_evaluation
from storage.database import Database


CN_TZ = timezone(timedelta(hours=8))


class Phase5AutonomyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="elysia_test_p5_")
        self.root = Path(self.temp.name)
        self.db = Database(self.root / "test.db")
        self.now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=CN_TZ)
        self.bus = EventBus()
        self.scheduler = UnifiedAutonomousScheduler(
            self.db,
            self.bus,
            policy=BudgetPolicy(
                max_daily_autonomous_calls=4,
                max_daily_tokens=10_000,
                max_daily_cost_cny=0.20,
                autonomous_failure_circuit_threshold=2,
            ),
            clock=lambda: self.now,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def test_5a_priority_dedup_and_mode_privilege_guard(self) -> None:
        with self.assertRaises(PrivilegeEscalationError):
            self.scheduler.switch_mode(
                "TASK",
                reason="非法扩权尝试",
                authorized_by="user",
                authorized_goal_id="g1",
                requested_tools=("knowledge_lookup", "arbitrary_code_exec"),
            )
        self.scheduler.switch_mode(
            "TASK", reason="合法推进目标", authorized_by="user", authorized_goal_id="g1"
        )

        order: list[str] = []
        r1 = self.scheduler.submit_task(
            kind="proactive_chat",
            trigger_reason="低优问候",
            source_event="evt_pro_1",
            handler=lambda _ct: order.append("proactive") or TaskExecutionResult(),
        )
        r_dup = self.scheduler.submit_task(
            kind="proactive_chat",
            trigger_reason="重复事件",
            source_event="evt_pro_1",
            handler=lambda _ct: order.append("dup") or TaskExecutionResult(),
        )
        self.assertTrue(r1["accepted"])
        self.assertTrue(r_dup["deduplicated"])
        self.assertFalse(r_dup["accepted"])

        self.scheduler.submit_task(
            kind="background_learning",
            trigger_reason="后台学习",
            source_event="evt_learn_1",
            handler=lambda _ct: order.append("learn") or TaskExecutionResult(),
        )
        self.scheduler.submit_task(
            kind="goal_step",
            trigger_reason="推进目标",
            source_event="evt_goal_1",
            goal_id="g1",
            handler=lambda _ct: order.append("goal") or TaskExecutionResult(),
        )
        self.scheduler.submit_task(
            kind="user_task",
            trigger_reason="用户提问",
            source_event="evt_user_1",
            handler=lambda _ct: order.append("user") or TaskExecutionResult(),
        )
        self.scheduler.drain_bounded(10)
        self.assertEqual(order, ["user", "goal", "learn", "proactive"])

    def test_5a_emergency_stop_suppresses_inflight_send_but_accounts_cost(self) -> None:
        in_call = threading.Event()
        finish_call = threading.Event()
        sent: list[str] = []

        def _inflight(_ct: CancelToken) -> TaskExecutionResult:
            in_call.set()
            finish_call.wait(timeout=3.0)
            return TaskExecutionResult(
                model_called=True,
                consumed_tokens=800,
                consumed_cost_cny=0.012,
                outbound_message="停止后不应发送的文本",
            )

        self.scheduler.submit_task(
            kind="proactive_chat",
            trigger_reason="在途生成测试",
            source_event="inflight_1",
            cancellable=False,
            handler=_inflight,
            outbound_sender=lambda m: sent.append(m) is None or True,
        )
        res_holder: list[dict | None] = []
        worker = threading.Thread(target=lambda: res_holder.append(self.scheduler.step()))
        worker.start()
        self.assertTrue(in_call.wait(timeout=2.0))
        self.scheduler.submit_task(
            kind="background_learning",
            trigger_reason="排队待取消任务",
            source_event="queued_1",
            handler=lambda _ct: TaskExecutionResult(),
        )

        stop_res = self.scheduler.emergency_stop(reason="manual_stop")
        self.assertEqual(stop_res["cancelled_queued"], 1)
        finish_call.set()
        worker.join(timeout=3.0)

        self.assertEqual(sent, [])
        self.assertEqual(res_holder[0]["status"], "SUPPRESSED_AFTER_STOP")
        budget = self.scheduler.budget_summary()
        self.assertEqual(budget["committed_tokens"], 800)
        self.assertAlmostEqual(budget["committed_cost_cny"], 0.012, places=6)

    def test_interrupted_user_task_can_be_explicitly_resubmitted_after_restart(self) -> None:
        calls = []
        submission = {
            "kind": "user_task", "trigger_reason": "test explicit task",
            "source_event": "before_restart_user",
            "handler": lambda _token: calls.append("ran") or TaskExecutionResult(),
        }
        created = self.scheduler.submit_task(**submission)
        recovered = UnifiedAutonomousScheduler(self.db, self.bus, clock=lambda: self.now)
        self.assertEqual(recovered.recover_from_restart()["settled_unexecuted_user_tasks"], 1)
        self.assertIsNone(recovered.step())
        recovered.emergency_stop()
        self.assertEqual(recovered.submit_task(**submission)["reason"], "scheduler_paused")
        recovered.resume()

        retried = recovered.submit_task(**submission)
        self.assertTrue(retried["accepted"])
        self.assertEqual(retried["task_id"], created["task_id"])
        self.assertTrue(recovered.submit_task(**submission)["deduplicated"])
        self.assertEqual(recovered.step()["status"], "COMPLETED")
        self.assertTrue(recovered.submit_task(**submission)["deduplicated"])
        self.assertEqual(calls, ["ran"])

    def test_restart_does_not_allow_replaying_inflight_user_task(self) -> None:
        submission = {
            "kind": "user_task", "trigger_reason": "test in-flight user",
            "source_event": "before_restart_inflight",
            "handler": lambda _token: self.fail("in-flight task must not replay"),
        }
        task = self.scheduler.submit_task(**submission)
        self.db.execute(
            "UPDATE autonomous_tasks SET status='RUNNING', started_at=? WHERE task_id=?",
            (self.now.isoformat(), task["task_id"]),
        )
        recovered = UnifiedAutonomousScheduler(self.db, self.bus, clock=lambda: self.now)
        self.assertEqual(recovered.recover_from_restart()["interrupted_inflight"], 1)
        self.assertTrue(recovered.submit_task(**submission)["deduplicated"])
        self.assertIsNone(recovered.step())

    def test_5a_restart_recovery_never_resends_stale_proactive_and_failure_keeps_passive(self) -> None:
        self.scheduler.submit_task(
            kind="proactive_chat",
            trigger_reason="崩溃前排队主动消息",
            source_event="before_restart_pro",
            ttl_seconds=30,
            handler=lambda _ct: TaskExecutionResult(outbound_message="不应补发"),
        )
        self.now = self.now + timedelta(minutes=5)
        recovered_sched = UnifiedAutonomousScheduler(
            self.db,
            EventBus(),
            policy=self.scheduler.policy,
            clock=lambda: self.now,
        )
        rec = recovered_sched.recover_from_restart()
        self.assertEqual(rec["expired_proactive_or_stale"], 1)
        self.assertIsNone(recovered_sched.step())

        # 连续两次自主失败触发回退，但被动 user_task 仍正常服务
        for idx in range(2):
            recovered_sched.submit_task(
                kind="background_learning",
                trigger_reason="故障注入",
                source_event=f"fail_{idx}",
                max_retries=0,
                handler=lambda _ct: (_ for _ in ()).throw(RuntimeError("boom")),
            )
            recovered_sched.step()

        snap = recovered_sched.frontend_status_snapshot()
        self.assertTrue(snap["autonomous_disabled"])
        self.assertFalse(
            recovered_sched.submit_task(
                kind="proactive_chat",
                trigger_reason="回退后主动尝试",
                source_event="after_disable_pro",
                handler=lambda _ct: TaskExecutionResult(),
            )["accepted"]
        )
        u_sub = recovered_sched.submit_task(
            kind="user_task",
            trigger_reason="用户被动聊天",
            source_event="after_disable_user",
            handler=lambda _ct: TaskExecutionResult(summary="被动回复可用"),
        )
        self.assertTrue(u_sub["accepted"])
        self.assertEqual(recovered_sched.step()["status"], "COMPLETED")

    def test_5b_unknown_usage_and_resource_leak_trigger_passive_fallback(self) -> None:
        rss = 40.0
        monitor = ContinuousRuntimeMonitor(
            self.db,
            self.scheduler,
            thresholds=MonitorThresholds(sustained_growth_window=4, max_sustained_rss_growth_mb=15.0),
            resource_probe=lambda: (rss, 50),
            clock=lambda: self.now,
        )
        for i in range(4):
            self.now = self.now + timedelta(minutes=5)
            rss = 40.0 + i * 7.0
            sample = monitor.record_sample(scenario_phase="leak_test")
        self.assertTrue(sample["fallback_triggered"])
        self.assertTrue(self.scheduler.frontend_status_snapshot()["autonomous_disabled"])

    def test_5c_temporal_split_envelope_sufficiency_and_canary_rollback(self) -> None:
        envelope = ImmutableSafetyEnvelope(max_daily_sends=4, max_daily_cost_cny=0.20)
        base = ProactivePolicyParams("base", interest_threshold=0.55, daily_cost_cap_cny=0.10)
        with self.assertRaises(PolicyEnvelopeViolationError):
            envelope.validate(ProactivePolicyParams("illegal_cap", daily_send_cap=10, daily_cost_cap_cny=0.10))

        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=CN_TZ)
        with self.assertRaises(TemporalLeakageError):
            temporal_train_eval_split(
                [
                    FeedbackEpisode("e1", "dup_turn", t0, 10, 0.8, 4000, 0, True, False),
                    FeedbackEpisode("e2", "dup_turn", t0 + timedelta(days=2), 11, 0.8, 4000, 0, True, False),
                ],
                split_at=t0 + timedelta(days=1),
            )

        opt = ConstrainedThresholdOptimizer(envelope=envelope)
        # 样本不足保持原规则
        res_small = opt.evaluate_candidates(
            baseline=base,
            candidates=[ProactivePolicyParams("c1", interest_threshold=0.75, daily_cost_cap_cny=0.10)],
            episodes=[FeedbackEpisode("e1", "t1", t0, 10, 0.8, 4000, 0, True, False)],
            split_at=t0 + timedelta(hours=1),
        )
        self.assertEqual(res_small["decision"], "RETAIN_RULE_BASELINE")

        router = CanaryPolicyRouter(
            baseline=base,
            envelope=envelope,
            canary=ProactivePolicyParams("c1", interest_threshold=0.75, daily_cost_cap_cny=0.10),
            canary_ratio=0.10,
        )
        rb = router.record_live_outcome("canary", spoke=True, boundary_violation=True)
        self.assertTrue(rb["rolled_back"])
        arm, chosen = router.select_policy("any_key")
        self.assertEqual(arm, "control")
        self.assertEqual(chosen.policy_id, "base")

    def test_full_phase5_evaluation_runner_passes(self) -> None:
        report = run_phase5_evaluation(output_dir=self.root / "out")
        self.assertTrue(report["overall_isolated_passed"])
        self.assertFalse(report["real_24h_runtime_verified"])
        self.assertFalse(report["real_7d_runtime_verified"])
        self.assertTrue(report["5A_unified_scheduler_and_stop"]["passed"])
        self.assertTrue(report["5B_continuous_runtime_simulation"]["passed"])
        self.assertTrue(report["5C_constrained_policy_optimization"]["passed"])


if __name__ == "__main__":
    unittest.main()
