"""学习环阶段 2 验收：三级验证闭环 + 预算控制器 + 错误修正链。

设计约束沿用阶段 1：离线 + mock 模型，验证算法走本地降级路径。
测试覆盖成果入库、三级验证、预算耗尽暂停、连续失败暂停、错误降级。
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from learning.verification import VerificationResult
from model.model_adapter import MockModelAdapter, ModelResponse
from tests.helpers import SystemHarness


class LearningSessionTests(unittest.TestCase):
    """阶段 2 核心：session 生命周期 + 方法执行 + 成果入库。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia
        self.sm = self.harness.system.learning_sessions  # session manager

    def tearDown(self) -> None:
        self.harness.close()

    # --- 审议立项 → 自动创建 session ---

    def test_deliberate_creates_session(self) -> None:
        self.elysia.learning.enqueue("黑洞信息悖论", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        self.assertEqual(result["decision"], "ADOPTED")
        self.assertIn("session_id", result, "立项应自动创建 session 并写入返回值")
        session = self.sm.get_session(result["session_id"])
        self.assertIsNotNone(session)
        self.assertEqual(session["topic"], "黑洞信息悖论")
        self.assertEqual(session["stage"], "INIT")
        self.assertEqual(session["status"], "ACTIVE")

    # --- 方法执行 + 成果入库 ---

    def test_execute_model_infer_stores_hypothesis(self) -> None:
        """执行 MODEL_INFER → 成果入库为 HYPOTHESIS + UNCERTAIN。"""
        self.elysia.learning.enqueue("量子隧穿效应", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        sid = result["session_id"]

        exec_result = self.elysia.execute_learning(sid)
        self.assertTrue(exec_result.get("learned"), f"应学到东西，实际: {exec_result}")
        self.assertEqual(exec_result["method"], "MODEL_INFER")
        self.assertIn("memory_id", exec_result)

        session = self.sm.get_session(sid)
        self.assertEqual(session["stage"], "LEARNED")
        self.assertIsNotNone(session["memory_id"])
        self.assertIsNotNone(session["knowledge"])
        self.assertEqual(session["source_type"], "HYPOTHESIS")

    def test_execute_memory_infer_with_relevant_memories(self) -> None:
        """有相关记忆时自动选择 MEMORY_INFER 方法。"""
        # 先写两条相关记忆
        self.harness.write_memory("量子力学的核心是波粒二象性", mem_type="semantic")
        self.harness.write_memory("不确定性原理限制了同时测量位置和动量", mem_type="semantic")

        self.elysia.learning.enqueue("量子力学核心", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        sid = result["session_id"]

        exec_result = self.elysia.execute_learning(sid)
        # 有 ≥2 条相关记忆时 → 自动选 MEMORY_INFER
        self.assertTrue(exec_result.get("learned"))
        self.assertEqual(exec_result["method"], "MEMORY_INFER")

    def test_source_type_discipline_no_auto_upgrade(self) -> None:
        """SYSTEM_INFERENCE 永不自动升级；入库来源强制 HYPOTHESIS。"""
        self.elysia.learning.enqueue("时空曲率", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        sid = result["session_id"]

        self.elysia.execute_learning(sid)
        session = self.sm.get_session(sid)
        # 入库后 source_type 必须是 HYPOTHESIS，不管方法是 MEMORY_INFER 还是 MODEL_INFER
        self.assertEqual(session["source_type"], "HYPOTHESIS")


class VerificationTests(unittest.TestCase):
    """阶段 2 核心：三级验证闭环 + 预算/失败联动。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia
        self.sm = self.harness.system.learning_sessions
        self.verifier = self.harness.system.learning_verifier
        # 显式非 fallback 的测试模型：复述原提示，只验证流程，不伪造云端可用。
        echo = patch.object(
            self.harness.system.model, "generate",
            side_effect=lambda messages, context=None: ModelResponse(
                messages[-1]["content"], "test", "test-echo", 0, fallback=False,
            ),
        )
        echo.start()
        self.addCleanup(echo.stop)

    def tearDown(self) -> None:
        self.harness.close()

    def _setup_session_with_knowledge(self) -> str:
        """工具：快速建一个有 knowledge 的 session，返回 session_id。"""
        self.harness.write_memory(
            "E=mc²是质能方程，由爱因斯坦提出，揭示了质量与能量的等价关系",
            mem_type="semantic",
        )
        self.elysia.learning.enqueue("质能方程", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        sid = result["session_id"]
        self.elysia.execute_learning(sid)
        # 手动塞入一段有结构的知识文本（mock 模型输出过短，本地降级也需要知识够长）
        self.harness.db.execute(
            "UPDATE learning_sessions SET knowledge = ?, stage = 'LEARNED' "
            "WHERE session_id = ?",
            (
                "质能方程 E 等于 mc 平方，是爱因斯坦在狭义相对论中提出的公式。"
                "它表明质量和能量可以相互转换，一个物体的能量等于它的质量乘以光速的平方。"
                "核反应中质量亏损释放巨大能量就是这个原理的体现。",
                sid,
            ),
        )
        return sid

    # --- 三级验证跑完 ---

    def test_three_level_verification_runs_to_completion(self) -> None:
        """三级验证跑完 → verification_count=3 → stage=DONE。"""
        sid = self._setup_session_with_knowledge()
        result = self.elysia.verify_learning(sid)
        self.assertTrue(result["ok"], f"验证应正常跑完: {result}")
        self.assertEqual(result["passed"], 3, f"三级应全通过（本地降级宽松），实际 passed={result['passed']}")
        session = self.sm.get_session(sid)
        self.assertEqual(session["verification_count"], 3)
        self.assertEqual(session["stage"], "DONE")
        self.assertEqual(session["status"], "DONE")

    def test_paused_writes_do_not_start_learning(self) -> None:
        self.elysia.learning.enqueue("暂停测试", reason="test", source="test")
        sid = self.elysia.learning.deliberate()["session_id"]
        before = self.sm.get_session(sid)
        memories_before = self.harness.system.memory.stats()["total"]
        self.harness.system.subject.update(important_writes_paused=True)

        result = self.elysia.execute_learning(sid)

        self.assertIn("暂停", result["error"])
        after = self.sm.get_session(sid)
        self.assertEqual(after["total_attempts"], before["total_attempts"])
        self.assertEqual(self.harness.system.memory.stats()["total"], memories_before)

    def test_pause_during_model_call_blocks_learning_result_write(self) -> None:
        self.elysia.learning.enqueue("返回前暂停", reason="test", source="test")
        sid = self.elysia.learning.deliberate()["session_id"]
        memories_before = self.harness.system.memory.stats()["total"]

        def pause_and_answer(messages, context=None):
            self.harness.system.subject.update(important_writes_paused=True)
            return ModelResponse(
                "这是一段足够长但不得在暂停后写入的学习成果。",
                "test", "test-model", 0, fallback=False,
            )

        with patch.object(
            self.harness.system.model, "generate", side_effect=pause_and_answer,
        ):
            result = self.elysia.execute_learning(sid)

        self.assertFalse(result["learned"])
        self.assertIn("暂停", result["error"])
        session = self.sm.get_session(sid)
        self.assertIsNone(session["knowledge"])
        self.assertIsNone(session["memory_id"])
        self.assertEqual(session["stage"], "INIT")
        self.assertEqual(self.harness.system.memory.stats()["total"], memories_before)

    def test_pause_during_verification_blocks_subsequent_result_writes(self) -> None:
        sid = self._setup_session_with_knowledge()

        def pause_and_answer(messages, context=None):
            self.harness.system.subject.update(important_writes_paused=True)
            return ModelResponse(
                messages[-1]["content"], "test", "test-echo", 0, fallback=False,
            )

        with patch.object(
            self.harness.system.model, "generate", side_effect=pause_and_answer,
        ):
            result = self.elysia.verify_learning(sid)

        self.assertFalse(result["ok"])
        self.assertIn("未写入", result["error"])
        session = self.sm.get_session(sid)
        self.assertEqual(session["consistency_pass"], 1)
        self.assertIsNone(session["retell_pass"])
        self.assertIsNone(session["application_pass"])
        self.assertEqual(session["verification_count"], 1)
        self.assertEqual(session["stage"], "APPLICATION")

    def test_verification_does_not_revive_paused_session(self) -> None:
        sid = self._setup_session_with_knowledge()

        def pause_during_retell(knowledge_text, session_id):
            self.sm.pause_session(sid, reason="验证期间人工暂停")
            return VerificationResult("RETELL", True, "暂停前已完成验证")

        with patch.object(self.verifier, "verify_retell", side_effect=pause_during_retell):
            result = self.elysia.verify_learning(sid)

        self.assertFalse(result["ok"])
        self.assertIn("暂停或结束", result["error"])
        session = self.sm.get_session(sid)
        self.assertEqual(session["status"], "PAUSED")
        self.assertEqual(session["consistency_pass"], 1)
        self.assertIsNone(session["retell_pass"])
        self.assertIsNone(session["application_pass"])
        self.assertEqual(session["verification_count"], 1)
        self.assertEqual(session["stage"], "APPLICATION")

    def test_verification_summary_skips_integration_after_session_pause(self) -> None:
        sid = self._setup_session_with_knowledge()

        def pause_after_results(session_id):
            self.sm.pause_session(sid, reason="验证完成后汇总前暂停")
            return [
                VerificationResult(level, True, "测试通过")
                for level in ("CONSISTENCY", "RETELL", "APPLICATION")
            ]

        with patch.object(self.verifier, "run_all", side_effect=pause_after_results), patch.object(
            self.sm.integration, "on_session_success"
        ) as integrate:
            result = self.elysia.verify_learning(sid)

        self.assertFalse(result["ok"])
        self.assertIn("暂停或结束", result["error"])
        integrate.assert_not_called()
        session = self.sm.get_session(sid)
        self.assertEqual(session["status"], "PAUSED")
        self.assertEqual(session["verification_count"], 0)

    def test_paused_writes_do_not_run_verification(self) -> None:
        sid = self._setup_session_with_knowledge()
        self.harness.system.subject.update(important_writes_paused=True)
        result = self.elysia.verify_learning(sid)
        self.assertFalse(result["ok"])
        session = self.sm.get_session(sid)
        self.assertIsNone(session["consistency_pass"])
        self.assertIsNone(session["retell_pass"])
        self.assertIsNone(session["application_pass"])

    def test_missing_model_cannot_pass_retell_or_application(self) -> None:
        self.verifier.model = None
        knowledge = self.sm.get_session(self._setup_session_with_knowledge())["knowledge"]
        self.assertFalse(self.verifier.verify_retell(knowledge, "test").passed)
        self.assertFalse(self.verifier.verify_application(knowledge, "test").passed)

    def test_mock_fallback_cannot_pass_retell_or_application(self) -> None:
        self.verifier.model = MockModelAdapter()
        knowledge = self.sm.get_session(self._setup_session_with_knowledge())["knowledge"]
        self.assertFalse(self.verifier.verify_retell(knowledge, "test").passed)
        self.assertFalse(self.verifier.verify_application(knowledge, "test").passed)

    # --- 第一级：一致性冲突登记 ---

    def test_consistency_registers_pending_conflict(self) -> None:
        """新知识与既有记忆疑似矛盾 → 登记 PENDING（不认定事实矛盾）。"""
        # 先写一条相反记忆
        self.harness.write_memory(
            "E 不等于 mc 平方，质能方程的说法是错误的",
            mem_type="semantic",
        )
        self.elysia.learning.enqueue("质能方程", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        sid = result["session_id"]
        self.harness.db.execute(
            "UPDATE learning_sessions SET knowledge = ?, stage = 'LEARNED', "
            "updated_at = ? WHERE session_id = ?",
            ("质能方程 E 等于 mc 平方，由爱因斯坦提出，核反应中释放能量", "2026-11-12T00:00:00", sid),
        )
        # 跑一致性验证
        v = self.verifier.run_level(sid, "CONSISTENCY")
        # 应该发现疑似矛盾（两边一个有否定词一个没有）
        conflicts = v.conflicts
        self.assertIsNotNone(conflicts, "应发现疑似矛盾并登记")
        self.assertGreaterEqual(len(conflicts), 1)
        # 但不阻断入库（验证 passed=True）
        self.assertTrue(v.passed)

        # 确认 memory_conflicts 表有记录
        row = self.harness.db.query_one(
            "SELECT * FROM memory_conflicts WHERE status = 'PENDING'"
        )
        self.assertIsNotNone(row, "疑似矛盾应登记为 PENDING 待核查")

    # --- 预算耗尽暂停 ---

    def test_attempt_budget_exhausted_pauses_session(self) -> None:
        """单目标 budget_attempts 默认 3，用完后 execute_method 返回 budget 耗尽。"""
        sid = self._setup_session_with_knowledge()
        # 已经 execute 了 1 次 + 手动塞入 knowledge → total_attempts 应 > 0
        # 把 budget 调小到 2 以触发
        self.harness.db.execute(
            "UPDATE learning_sessions SET budget_attempts = 2 WHERE session_id = ?",
            (sid,),
        )
        self.elysia.execute_learning(sid)  # 第 2 次
        third = self.elysia.execute_learning(sid)  # 第 3 次
        # 第 3 次应被 budget 拦截（budget=2 已用完）
        self.assertIn("error", third, f"预算耗尽应返回 error，实际: {third}")
        self.assertEqual(third.get("error"), "ATTEMPT_BUDGET_EXHAUSTED")

    # --- 连续失败自动暂停 ---

    def test_consecutive_failures_auto_pause(self) -> None:
        """连续 2 次验证失败 → 自动标记 PAUSED。"""
        sid = self._setup_session_with_knowledge()
        # 把 knowledge 改成过短的，让 RETELL 和 APPLICATION 本地降级判定失败
        self.harness.db.execute(
            "UPDATE learning_sessions SET knowledge = 'ABC', stage = 'LEARNED' "
            "WHERE session_id = ?",
            (sid,),
        )
        result = self.elysia.verify_learning(sid)
        # 短文本在本地降级下 RETELL 可能宽松通过但 APPLICATION 会失败（len < 20）
        # 关键：fail_count 应增加，paused 可能或可能不触发取决于 passed 数
        session = self.sm.get_session(sid)
        # 不管怎样，status 应该还在 ACTIVE 或 PAUSED（短知识的验证行为是可预测的宽松失败）
        self.assertIn(session["status"], ("ACTIVE", "PAUSED"))
        # 但 CONSECUTIVE_FAIL_PAUSE=2，所以如果连续两轮 run_verification 都有失败 → 暂停
        for _ in range(3):
            self.elysia.verify_learning(sid)
            session = self.sm.get_session(sid)
            if session["status"] == "PAUSED":
                break
        # 连续多次失败后应该暂停
        self.assertEqual(session["status"], "PAUSED")
        self.assertIsNotNone(session["pause_reason"])


class CorrectionTests(unittest.TestCase):
    """阶段 2 核心：错误修正链。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia
        self.sm = self.harness.system.learning_sessions

    def tearDown(self) -> None:
        self.harness.close()

    def test_correction_degrades_memory_confidence(self) -> None:
        """确认知识错误 → memory confidence × 0.8（方案第八条）。"""
        self.elysia.learning.enqueue("虚构知识点", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        sid = result["session_id"]
        self.elysia.execute_learning(sid)

        session = self.sm.get_session(sid)
        memory_id = session["memory_id"]

        # 拿到当前 confidence
        mem_row = self.harness.db.query_one(
            "SELECT confidence FROM memories WHERE id = ?", (memory_id,)
        )
        original_conf = float(mem_row["confidence"])

        # 执行修正
        ret = self.elysia.learning_correction(sid, note="用户澄清这是错误信息")
        self.assertTrue(ret["ok"])

        # confidence 应被 ×0.8
        mem_row2 = self.harness.db.query_one(
            "SELECT confidence FROM memories WHERE id = ?", (memory_id,)
        )
        new_conf = float(mem_row2["confidence"])
        self.assertAlmostEqual(new_conf, original_conf * 0.8, places=3)


class SessionStatusTests(unittest.TestCase):
    """阶段 2：session 状态管理与 overview 集成。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia
        self.sm = self.harness.system.learning_sessions

    def tearDown(self) -> None:
        self.harness.close()

    def test_pause_resume_abandon_complete(self) -> None:
        """四种 session 状态转换能正常切换。"""
        self.elysia.learning.enqueue("状态测试", reason="对话缺口", source="dialogue_uncertainty")
        result = self.elysia.learning.deliberate()
        sid = result["session_id"]

        self.elysia.pause_learning(sid, reason="暂时放一放")
        self.assertEqual(self.sm.get_session(sid)["status"], "PAUSED")

        self.elysia.resume_learning(sid)
        self.assertEqual(self.sm.get_session(sid)["status"], "ACTIVE")

        self.elysia.abandon_learning(sid, reason="放弃了")
        self.assertEqual(self.sm.get_session(sid)["status"], "ABANDONED")

        # 再创建一个 session 测试 complete
        self.elysia.learning.enqueue("完成测试", reason="对话缺口", source="dialogue_uncertainty")
        result2 = self.elysia.learning.deliberate()
        sid2 = result2["session_id"]
        self.elysia.complete_learning(sid2)
        self.assertEqual(self.sm.get_session(sid2)["status"], "DONE")

    def test_overview_includes_sessions_and_budget(self) -> None:
        """learning_overview() 应追加 sessions 列表和 daily_remaining。"""
        self.elysia.learning.enqueue("overview 测试", reason="对话缺口", source="dialogue_uncertainty")
        self.elysia.learning.deliberate()

        overview = self.elysia.learning_overview()
        self.assertIn("sessions", overview)
        self.assertIn("daily_remaining", overview["budget"])
        self.assertGreaterEqual(len(overview["sessions"]), 1)


if __name__ == "__main__":
    unittest.main()
