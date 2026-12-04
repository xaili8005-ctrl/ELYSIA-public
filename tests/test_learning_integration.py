"""学习环阶段 3 验收：兴趣-人格联动 + 知识关联网络。

核心验证点：
1. session 三级验证全过 → integration.on_session_success 触发；
2. topic 关键词匹配 L3 preference key → propose_change("L3")；
3. 单次学习 delta=0.1 × alpha=0.15 → proposed_delta=0.015 → 远低于 L3 limit=0.20 → 自动应用；
4. L0/L1 永不受学习影响；
5. memory_relations 表自动建 RELATED 边；
6. knowledge_graph 查询门面返回 nodes + edges。
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from model.model_adapter import ModelResponse
from tests.helpers import SystemHarness


class IntegrationBaseTests(unittest.TestCase):
    """所有阶段 3 测试共享的 helper。"""

    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.elysia = self.harness.elysia
        self.sm = self.harness.system.learning_sessions
        self.vi = self.harness.system.learning_integration
        # 显式非 fallback 的测试模型，避免把 Mock 输出误当成三级验证通过。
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

    def _setup_session_full_knowledge(self, topic: str) -> str:
        self.elysia.learning.enqueue(topic, reason="t", source="dialogue_uncertainty")
        cycle = self.elysia.learning_cycle()
        # 如果触发并发/预算门控，先把所有 ACTIVE session 标记为 DONE 再重试
        if cycle["decision"] != "ADOPTED":
            self.harness.db.execute(
                "UPDATE learning_sessions SET status = 'DONE' WHERE status = 'ACTIVE'"
            )
            # 同时释放 goals 表的并发
            self.harness.db.execute(
                "UPDATE goals SET status = 'COMPLETED' WHERE title LIKE '学习：%' "
                "AND status IN ('PLANNED', 'PARTIAL')"
            )
            cycle = self.elysia.learning_cycle()
        self.assertEqual(cycle["decision"], "ADOPTED", f"应成功立项，实际: {cycle}")
        sid = cycle["session_id"]
        self.elysia.execute_learning(sid)
        self.harness.db.execute(
            "UPDATE learning_sessions SET knowledge = ?, stage = 'LEARNED', "
            "consistency_pass = NULL, retell_pass = NULL, application_pass = NULL, "
            "updated_at = ? WHERE session_id = ?",
            (
                f"{topic}是一个重要的概念。它包含以下几个核心要点：第一，{topic}的基本定义和原理。"
                f"第二，{topic}在实际应用中的具体表现。第三，关于{topic}的重要发现和前沿进展。"
                f"围绕{topic}的研究已经持续了很长时间，并且不断有新的成果出现。",
                "2026-11-12T00:00:00",
                sid,
            ),
        )
        return sid

    def _make_done_session(self, topic: str) -> str:
        sid = self._setup_session_full_knowledge(topic)
        self.elysia.verify_learning(sid)
        return sid


class IntegrationTriggerTests(IntegrationBaseTests):
    """session DONE → integration.on_session_success 触发。"""

    def test_full_verification_triggers_integration(self) -> None:
        sid = self._setup_session_full_knowledge("量子力学原理")
        result = self.elysia.verify_learning(sid)
        self.assertEqual(result["passed"], 3)
        self.assertIsNotNone(result.get("integration"))
        self.assertIn("memory_id", result["integration"])

    def test_no_integration_when_partial_failure(self) -> None:
        sid = self._setup_session_full_knowledge("测试主题")
        self.harness.db.execute(
            "UPDATE learning_sessions SET knowledge = 'ABC 短文本', stage = 'LEARNED', "
            "updated_at = '2026-11-12T00:00:00' WHERE session_id = ?",
            (sid,),
        )
        result = self.elysia.verify_learning(sid)
        self.assertNotEqual(result["passed"], 3)


class PersonalityInfluenceTests(IntegrationBaseTests):
    """兴趣-人格联动：topic 关键词匹配 L3 → propose_change。"""

    def test_topic_matches_l3_preference(self) -> None:
        self._make_done_session("量子力学原理与数学结构")
        rows = self.harness.db.query(
            "SELECT * FROM personality_changes WHERE layer = 'L3' "
            "ORDER BY created_at DESC LIMIT 10"
        )
        self.assertGreaterEqual(len(rows), 1, "应触发 L3 偏好变化")
        keys_hit = {r["key"] for r in rows}
        self.assertTrue(
            keys_hit & {"structure", "detailed_explanation", "novelty", "quiet_reflection"},
            f"应命中 L3 偏好之一，实际命中: {keys_hit}"
        )

    def test_single_delta_auto_applied_not_pending(self) -> None:
        self._make_done_session("宇宙星空天体物理")
        rows = self.harness.db.query(
            "SELECT * FROM personality_changes WHERE layer = 'L3'"
        )
        self.assertGreaterEqual(len(rows), 1)
        for r in rows:
            self.assertEqual(
                r["status"], "APPLIED",
                f"单次学习应自动应用（delta×alpha远小于 L3 limit=0.20）"
            )

    def test_pending_changes_query_returns_list(self) -> None:
        self._make_done_session("艺术音乐创作")
        pending = self.elysia.learning_personality_pending()
        self.assertIsInstance(pending, list)

    def test_l0_l1_never_changed_by_learning(self) -> None:
        for i in range(3):
            self._make_done_session(f"文学诗散文内心冥想{i}")
        l0 = self.harness.db.query("SELECT * FROM personality_changes WHERE layer = 'L0'")
        l1 = self.harness.db.query("SELECT * FROM personality_changes WHERE layer = 'L1'")
        self.assertEqual(len(l0), 0, "L0 永不受学习影响")
        self.assertEqual(len(l1), 0, "L1 永不受学习影响（仅调 L3）")

    def test_pause_during_personality_review_blocks_write(self) -> None:
        original = self.harness.system.judgment.review_personality_change

        def pause_then_review(*args, **kwargs):
            self.harness.system.subject.update(important_writes_paused=True)
            return original(*args, **kwargs)

        with patch.object(
            self.harness.system.judgment, "review_personality_change",
            side_effect=pause_then_review,
        ):
            result = self.elysia.propose_personality_change(
                "L3", "creative_expression", 0.01, "race regression",
            )
        self.assertFalse(result["applied"])
        self.assertEqual(result["judgment"]["recommendation"], "block")
        self.assertEqual(
            self.harness.db.query("SELECT * FROM personality_changes WHERE layer = 'L3'"),
            [],
        )

    def test_learning_uses_subject_judgment_gateway(self) -> None:
        from unittest.mock import patch

        session_id = self._make_done_session("艺术音乐创作")
        with patch.object(
            self.harness.system.judgment, "review_personality_change",
            wraps=self.harness.system.judgment.review_personality_change,
        ) as review:
            self.harness.system.learning_integration.on_session_success(session_id)
        self.assertTrue(review.called)

    def test_learning_personality_write_respects_pause(self) -> None:
        self.harness.system.subject.update(important_writes_paused=True)
        result = self.harness.system.learning_integration._personality_influence("艺术音乐")
        self.assertTrue(result)
        self.assertTrue(all(item["status"] == "BLOCKED" for item in result))
        rows = self.harness.db.query(
            "SELECT * FROM personality_changes WHERE layer = 'L3'"
        )
        self.assertEqual(rows, [])


class KnowledgeRelationTests(IntegrationBaseTests):
    """知识关联网络：session DONE → memory_relations 建边。"""

    def test_related_edges_created_on_success(self) -> None:
        self.harness.write_memory(
            "量子力学基于波粒二象性原理，是现代物理学的基石", mem_type="semantic"
        )
        self.harness.write_memory(
            "量子隧穿效应描述粒子穿越能量势垒的量子现象", mem_type="semantic"
        )
        sid = self._setup_session_full_knowledge("量子力学波粒二象性隧穿")
        self.elysia.verify_learning(sid)
        session = self.sm.get_session(sid)
        mid = session["memory_id"]
        rels = self.harness.db.query(
            "SELECT * FROM memory_relations "
            "WHERE (from_id = ? OR to_id = ?) AND relation_type = 'RELATED'",
            (mid, mid),
        )
        self.assertGreaterEqual(len(rels), 1, "DONE 后应为新记忆建 RELATED 边")
        for r in rels:
            self.assertGreaterEqual(r["weight"], 0.0)
            self.assertLessEqual(r["weight"], 1.0)

    def test_knowledge_graph_query(self) -> None:
        self.harness.write_memory(
            "黑洞是时空曲率极高的天体", mem_type="semantic"
        )
        sid = self._setup_session_full_knowledge("黑洞时空曲率")
        self.elysia.verify_learning(sid)
        graph = self.elysia.knowledge_graph("黑洞时空曲率")
        self.assertIn("nodes", graph)
        self.assertIn("edges", graph)
        self.assertGreaterEqual(len(graph["nodes"]), 1)


if __name__ == "__main__":
    unittest.main()
