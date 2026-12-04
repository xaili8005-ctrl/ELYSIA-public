"""文字接口的跨模块回归：共享解析、时间边界、故障降级和替换实现。"""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import Mock, patch

from core.system_coordinator import SystemCoordinator
from language.context import ConversationContextProvider
from language.contracts import (
    ExpressionPlan, RerankScore, TurnContext, TurnMessage, TurnRequest,
)
from language.expression import DefaultExpressionPolicy
from language.rules import RulesLanguageAnalyzer, clarified_person_question
from model.model_adapter import ModelResponse
from server.http_api import ElysiaHTTPServer
from tests.helpers import SystemHarness, make_settings


class RecordingAnalyzer:
    def __init__(self):
        self.contexts = []
        self.results = []

    def analyze(self, context):
        self.contexts.append(context)
        result = RulesLanguageAnalyzer().analyze(context)
        self.results.append(result)
        return result


class LanguageInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.analyzer = RecordingAnalyzer()
        self.system.language.analyzer = self.analyzer

    def say(self, text, session="default"):
        return self.system.conversation.handle_input(text, conversation_id=session)

    def test_shared_analysis_changes_retrieval_prompt_and_memory(self):
        self.say("小白是我家养的一只猫。", "A")
        self.say("隔壁会话的秘密内容", "B")

        def interpret(context):
            base = self.analyzer.analyze(context)
            return replace(
                base, provider="test-analyzer", retrieval_query="小白 猫",
                claims=(replace(base.claims[0], kind="hypothesis", text="小白可能喜欢晒太阳"),),
            )

        self.system.language.analyzer = Mock(analyze=Mock(side_effect=interpret))
        policy = Mock(wraps=DefaultExpressionPolicy())
        self.system.language.expression_policy = policy
        with (
            patch.object(self.system.memory, "search", wraps=self.system.memory.search) as search,
            patch.object(self.system.emotion, "apply_from_dialogue", wraps=self.system.emotion.apply_from_dialogue) as emotion,
            patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate,
            patch.object(self.system.cognition, "memory_candidates", wraps=self.system.cognition.memory_candidates) as candidates,
        ):
            result = self.say("它可能也喜欢晒太阳。", "A")
        self.system.language.analyzer.analyze.assert_called_once()
        search.assert_called_once_with("小白 猫", limit=search.call_args.kwargs["limit"])
        context, analysis = emotion.call_args.args
        self.assertIs(policy.plan.call_args.args[0], context)
        self.assertIs(policy.plan.call_args.args[1], analysis)
        self.assertIs(candidates.call_args.args[1].language_analysis, analysis)
        self.assertTrue(any("小白" in item.content for item in context.history))
        self.assertFalse(any("秘密" in item.content for item in context.history))
        messages = generate.call_args.args[0]
        self.assertIn("小白可能喜欢晒太阳", messages[0]["content"])
        self.assertEqual(messages[-1]["content"], "它可能也喜欢晒太阳。")
        memory, = result["memories_written"]
        self.assertEqual(memory["source_type"], "HYPOTHESIS")
        self.assertIn("context:hypothesis", memory["tags"])
        stored = self.system.memory.get(memory["id"])
        provenance = json.loads(stored.evidence[0])
        self.assertEqual(provenance["message_id"], context.request.message_id)
        self.assertEqual(provenance["source_text"], "它可能也喜欢晒太阳。")

    def test_rules_resolve_person_clarification_and_admit_matching_location(self):
        self.say("小岚在书桌边整理信封，小苓在窗边整理信封。")
        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "你说的“她”是指小岚还是小苓？", "mock", "mock", 0,
        )):
            ambiguous = self.say("她在哪里整理信封？")
        self.assertEqual(ambiguous["trust_state"], "UNCERTAIN")
        self.assertEqual(ambiguous["language"]["uncertainty_reason"], "needs_clarification")

        resolved = self.say("我问的是小苓。")
        self.assertEqual(resolved["language"]["provider"], "local-reference")
        self.assertEqual(resolved["trust_state"], "CONFIDENT")
        self.assertIsNone(resolved["language"]["uncertainty_reason"])
        self.assertTrue(any(
            "小苓在窗边整理信封" in item["content"] and item["evidence_status"] == "accepted"
            for item in resolved["memories_used"]
        ))

    def test_person_resolution_requires_a_grounded_candidate_and_actual_clarification(self):
        history = (
            TurnMessage("fact", "user", "小岚在书桌边整理信封，小苓在窗边整理信封。", "t1"),
            TurnMessage("question", "user", "她在哪里整理信封？", "t2"),
        )
        unrelated = TurnContext(TurnRequest("我问的是小苓。"), (*history,
            TurnMessage("reply", "assistant", "我在听。", "t3")))
        self.assertIsNone(clarified_person_question(unrelated))
        generic = TurnContext(TurnRequest("我问的是小苓。"), (*history,
            TurnMessage("reply", "assistant", "你指的是哪位？", "t3")))
        self.assertEqual(clarified_person_question(generic), "小苓在哪里整理信封？")
        ungrounded = TurnContext(TurnRequest("我问的是小路。"), (*history,
            TurnMessage("reply", "assistant", "她指的是小岚还是小路？", "t3")))
        self.assertIsNone(clarified_person_question(ungrounded))

    def test_repeated_text_excludes_only_current_message_id(self):
        text = "我喜欢雨天读书。"
        self.say(text, "A")
        self.say("其他会话文字", "B")
        self.say(text, "A")
        context = self.analyzer.contexts[-1]
        old_users = [item for item in context.history if item.role == "user"]
        self.assertEqual([item.content for item in old_users], [text])
        self.assertNotEqual(old_users[0].message_id, context.request.message_id)
        self.assertEqual(len(context.history), 2)

    def test_context_budget_is_bounded_and_snapshot_immutable(self):
        self.say("我喜欢在雨天阅读很长很长的故事。")
        provider = ConversationContextProvider(self.system.db, max_chars=12)
        context = provider.build(TurnRequest("继续讲吧"))
        self.assertLessEqual(sum(len(item.content) for item in context.history), 12)
        self.assertTrue(context.history_truncated)
        with self.assertRaises(FrozenInstanceError):
            context.history = ()

    def test_queue_replay_uses_original_turn_boundary_and_prior_reply(self):
        self.system.sleep.state_machine.force("LIGHT_SLEEP")
        first = "我不吃辣"
        second = "刚才说错了，我其实是吃辣的"
        self.say(first, "A")
        self.say(second, "A")
        self.say("别的会话后来收到的消息", "B")
        self.assertEqual(self.analyzer.contexts, [])
        self.assertEqual(self.system.elysia.wake()["resumed_messages"], 3)
        first_context, second_context, other_context = self.analyzer.contexts
        self.assertEqual(first_context.history, ())
        self.assertEqual([item.role for item in second_context.history], ["user", "assistant"])
        self.assertEqual(second_context.history[0].content, first)
        self.assertFalse(any(second in item.content for item in first_context.history))
        self.assertEqual(other_context.history, ())
        previous_id, = second_context.history[-1].memory_ids
        self.assertEqual(self.system.memory.get(previous_id).lifecycle, "ARCHIVED")
        self.assertEqual(self.system.elysia.wake()["resumed_messages"], 0)
        users = [item for item in self.system.conversation.history(20) if item["role"] == "user"]
        self.assertEqual(len(users), 3)

    def test_context_load_failure_cannot_reuse_foreign_correction_target(self):
        original, = self.say("我不吃辣", "A")["memories_written"]
        self.system.language.context_provider = Mock(build=Mock(side_effect=RuntimeError("private detail")))
        result = self.say("刚才说错了，我其实是吃辣的", "A")
        self.assertFalse(result["language"]["context_available"])
        self.assertIn("context:correction_pending", result["memories_written"][0]["tags"])
        self.assertEqual(self.system.memory.get(original["id"]).version, 1)
        self.assertNotIn("private detail", str(result))

    def test_invalid_turn_anchor_falls_back_without_other_session_history(self):
        self.say("甲会话的原文", "A")
        row = self.system.db.query_one("SELECT conversation_id FROM conversation_records WHERE role = 'user'")
        request = TurnRequest("甲会话的原文", "B", row["conversation_id"])
        context = self.system.language.context(request)
        self.assertFalse(context.history_available)
        self.assertEqual(context.history, ())

    def test_analyzer_failure_keeps_reply_but_never_promotes_input_to_fact(self):
        self.system.language.analyzer = Mock(analyze=Mock(side_effect=TimeoutError("sensitive remote body")))
        result = self.say("我最喜欢在海边散步。")
        self.assertTrue(result["reply"])
        self.assertTrue(result["language"]["degraded"])
        memory, = result["memories_written"]
        self.assertIn("context:unparsed", memory["tags"])
        self.assertTrue(self.system.memory.get(memory["id"]).is_context_only)
        self.assertEqual(result["trust_state"], "UNCERTAIN")
        self.assertNotIn("sensitive remote body", str(result))
        self.system.language.analyzer = RulesLanguageAnalyzer()
        evaluation = self.system.cognition.analyze("我喜欢什么？")
        self.assertFalse(any(item.reference == memory["id"] for item in evaluation.evidences))

    def test_invalid_analysis_is_rejected_at_component_boundary(self):
        def invalid_source(context):
            base = RulesLanguageAnalyzer().analyze(context)
            return replace(base, claims=(replace(base.claims[0], source_text="并不存在的原文"),))

        def wrong_turn(context):
            return replace(RulesLanguageAnalyzer().analyze(context), request=TurnRequest("其他会话文字", "B"))

        def invalid_confidence(context):
            base = RulesLanguageAnalyzer().analyze(context)
            return replace(base, claims=(replace(base.claims[0], extraction_confidence=float("nan")),))

        def invalid_resolved_question(context):
            base = RulesLanguageAnalyzer().analyze(context)
            return replace(base, resolved_question="伪造的已澄清问题")

        for invalid in (invalid_source, wrong_turn, invalid_confidence, invalid_resolved_question):
            with self.subTest(case=invalid.__name__):
                self.system.language.analyzer = Mock(analyze=Mock(side_effect=invalid))
                result = self.say("我喜欢安静的森林。")
                self.assertTrue(result["language"]["degraded"])
                self.assertIn("context:unparsed", result["memories_written"][0]["tags"])

    def test_failed_conditional_analysis_preserves_one_unparsed_original(self):
        self.system.language.analyzer = Mock(analyze=Mock(side_effect=TimeoutError()))
        text = "火锅我吃辣，但早餐不吃辣"
        result = self.say(text)
        memory, = result["memories_written"]
        self.assertEqual(memory["content"], text)
        self.assertEqual(memory["summary"], text)
        self.assertIn("context:unparsed", memory["tags"])

    def test_legacy_history_without_reply_links_remains_readable(self):
        self.system.conversation._record("user", "旧版用户原文")
        self.system.conversation._record("assistant", "旧版助手原文")
        self.say("接着之前的话题聊吧。")
        self.assertEqual(
            [item.content for item in self.analyzer.contexts[-1].history],
            ["旧版用户原文", "旧版助手原文"],
        )

    def test_context_default_limit_is_six_messages_not_six_turns(self):
        for index in range(4):
            self.say(f"这是第{index}段历史消息。")
        self.say("继续读下一段。")
        context = self.analyzer.contexts[-1]
        self.assertEqual(len(context.history), 6)
        self.assertTrue(context.history_truncated)
        self.assertEqual(context.history[0].content, "这是第1段历史消息。")

    def test_extraction_confidence_is_not_fact_confidence(self):
        def certain_parser(context):
            base = RulesLanguageAnalyzer().analyze(context)
            return replace(base, claims=(replace(base.claims[0], extraction_confidence=1.0),))
        self.system.language.analyzer = Mock(analyze=Mock(side_effect=certain_parser))
        result = self.say("我喜欢看星星。")
        self.assertLess(result["memories_written"][0]["confidence"], 1.0)

    def test_only_knowledge_uncertainty_enqueues_learning_candidate(self):
        def topics():
            return self.system.db.query("SELECT topic FROM curiosity_queue ORDER BY rowid")

        result = self.say("什么是潮汐锁定")
        self.assertEqual(result["language"]["uncertainty_reason"], "insufficient_knowledge")
        self.assertEqual(len(topics()), 1)

        result = self.say("你还记得我上次提到的乐器吗？")
        self.assertEqual(result["language"]["uncertainty_reason"], "insufficient_memory_evidence")
        self.assertEqual(len(topics()), 1)

        analyzer = self.analyzer
        self.system.language.analyzer = Mock(analyze=Mock(side_effect=lambda context: replace(
            analyzer.analyze(context), clarifications=("请确认她指谁",),
        )))
        result = self.say("她后来去哪里了？")
        self.assertEqual(result["language"]["uncertainty_reason"], "needs_clarification")

        self.system.language.analyzer = Mock(analyze=Mock(side_effect=TimeoutError()))
        result = self.say("为什么雨后能看到彩虹？")
        self.assertEqual(result["language"]["uncertainty_reason"], "analysis_unavailable")
        self.assertEqual(len(topics()), 1)

    def test_report_speaker_reporter_and_subject_have_separate_fields(self):
        result = self.say("小雨说：小林不喜欢咖啡。")
        memory, = result["memories_written"]
        provenance = json.loads(self.system.memory.get(memory["id"]).evidence[0])
        self.assertEqual(provenance["speaker"], "user")
        self.assertEqual(provenance["reported_by"], "小雨")
        self.assertEqual(provenance["subject"], "unknown")
        self.assertTrue(self.system.memory.get(memory["id"]).is_context_only)

    def test_ambiguous_correction_candidates_do_not_archive_previous_memory(self):
        original, = self.say("我不吃辣")["memories_written"]
        analyzer = self.analyzer
        self.system.language.analyzer = Mock(analyze=Mock(side_effect=lambda context: replace(
            analyzer.analyze(context), correction_candidates=(original["id"], "another"),
        )))
        result = self.say("刚才说错了，我其实是吃辣的")
        self.assertIn("context:correction_pending", result["memories_written"][0]["tags"])
        self.assertEqual(self.system.memory.get(original["id"]).version, 1)

    def test_expression_policy_changes_prompt_without_changing_personality(self):
        before = self.system.personality.integrity_hash()
        self.system.language.expression_policy = Mock(
            plan=Mock(return_value=ExpressionPlan(("使用一句话承接用户的问题。",), provider="test-style")),
        )
        with patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate:
            result = self.say("请说一句今天的问候。")
        self.assertIn("使用一句话承接用户的问题。", generate.call_args.args[0][0]["content"])
        self.assertEqual(before, self.system.personality.integrity_hash())
        self.assertEqual(result["language"]["expression_provider"], "test-style")

    def test_expression_failure_uses_default_policy(self):
        self.system.language.expression_policy = Mock(plan=Mock(side_effect=RuntimeError("private body")))
        with patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate:
            result = self.say("今天我们一起读书吧。")
        self.assertTrue(result["language"]["expression_degraded"])
        self.assertIn("梦境来源不能当作现实经历", generate.call_args.args[0][0]["content"])
        self.assertNotIn("private body", str(result))

    def test_transport_exposes_same_language_status(self):
        api = ElysiaHTTPServer(self.system)
        http = api.handle_chat("今天我们一起看云。", "A")[1]
        ws = api._ws_dispatch(json.dumps({"type": "chat", "message": "今天一起看海。", "conversation_id": "B"}))
        self.assertEqual(http["language"]["provider"], "rules")
        self.assertEqual(ws["language"], http["language"])

    def test_reranker_can_reorder_candidates_without_rewriting_them(self):
        self.harness.write_memory("我喜欢看天空里的白云。")
        self.harness.write_memory("我喜欢看山间的白云。")
        before = self.system.memory.search("白云", limit=2)
        order = [item.memory.id for item in before]
        frozen = [(item.memory.id, item.memory.content, item.memory.source_type) for item in before]

        def reverse(query, candidates):
            self.assertEqual(query, "白云")
            with self.assertRaises(FrozenInstanceError):
                candidates[0].content = "被改写"
            return tuple(RerankScore(item.memory_id, float(i)) for i, item in enumerate(candidates))

        self.system.memory.reranker = Mock(rerank=Mock(side_effect=reverse))
        after = self.system.memory.search("白云", limit=2)
        self.assertEqual([item.memory.id for item in after], list(reversed(order)))
        self.assertEqual(sorted(frozen), sorted((item.memory.id, item.memory.content, item.memory.source_type) for item in after))

    def test_invalid_reranker_preserves_original_results(self):
        self.harness.write_memory("我喜欢看白云。")
        self.harness.write_memory("我喜欢拍白云。")
        baseline = [item.memory.id for item in self.system.memory.search("白云", limit=2)]
        invalid_results = (
            (), (RerankScore("foreign-memory", 1.0),),
            (RerankScore(baseline[0], 1.0), RerankScore(baseline[0], 0.0)),
            (RerankScore(baseline[0], float("nan")), RerankScore(baseline[1], 1.0)),
        )
        for invalid in invalid_results:
            with self.subTest(scores=invalid):
                self.system.memory.reranker = Mock(rerank=Mock(return_value=invalid))
                result = self.system.memory.search("白云", limit=2)
                self.assertEqual([item.memory.id for item in result], baseline)
                self.assertIn("重排序不可用", " ".join(result[0].reasons))


class CoordinatorInjectionTests(unittest.TestCase):
    def test_coordinator_accepts_components_without_external_dependencies(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root:
            settings = make_settings(Path(root))
            settings.ensure_dirs()
            provider = Mock(build=Mock(side_effect=lambda request: TurnContext(request)))
            analyzer = RecordingAnalyzer()
            policy = DefaultExpressionPolicy()
            reranker = Mock()
            system = SystemCoordinator(
                settings, context_provider=provider, language_analyzer=analyzer,
                expression_policy=policy, memory_reranker=reranker,
            )
            try:
                system.startup()
                self.assertIs(system.cognition.language, system.language)
                self.assertIs(system.memory.reranker, reranker)
                result = system.conversation.handle_input("你好")
                self.assertTrue(result["reply"])
                provider.build.assert_called_once()
                self.assertEqual(len(analyzer.contexts), 1)
                self.assertIs(system.language.expression_policy, policy)
            finally:
                system.shutdown()


if __name__ == "__main__":
    unittest.main()
