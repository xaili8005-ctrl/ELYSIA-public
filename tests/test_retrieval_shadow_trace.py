import copy
import unittest
from unittest.mock import patch

from cognition.cognition_engine import CognitionResult
from language.contracts import ExpressionPlan, LanguageAnalysis, TurnContext, TurnRequest
from language.turn_trace import empty_trace
from model.model_adapter import ModelResponse
from tests.helpers import SystemHarness


class RetrievalShadowTraceTests(unittest.TestCase):
    def setUp(self):
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system

    def test_shadow_counts_leave_model_payload_and_retrieval_unchanged(self):
        relevant = self.harness.write_memory("晴雯撕扇，湘云拾金麒麟")
        unrelated = self.harness.write_memory("雪原上的资料系统与重逢")
        engine = self.system.cognition
        build = engine.build_messages
        baseline = {}

        def compare_with_uninstrumented_render(*args, **kwargs):
            result = args[1]
            baseline["hits"] = copy.deepcopy(result.memories)
            no_trace = {key: value for key, value in kwargs.items() if key != "turn_trace"}
            baseline["messages"] = build(*args, **no_trace)
            rendered = build(*args, **kwargs)
            self.assertEqual(rendered, baseline["messages"])
            self.assertEqual(result.memories, baseline["hits"])
            return rendered

        with patch.object(engine, "build_messages", side_effect=compare_with_uninstrumented_render), patch.object(
            self.system.model, "generate", return_value=ModelResponse("收到。", "test", "test", 0),
        ) as model:
            result = self.system.conversation.handle_input(
                "这里", conversation_id="qq:private:10002",
                quoted_message={"status": "found", "sender": "assistant", "text": "晴雯撕扇与金麒麟"},
            )
        self.assertEqual(model.call_args.args[0], baseline["messages"])
        self.assertEqual(model.call_args.kwargs["context"]["memories"], baseline["hits"])
        self.assertEqual([item["id"] for item in baseline["hits"]], [relevant.id, unrelated.id])
        self.assertIn(unrelated.content, baseline["messages"][0]["content"])
        db = self.harness.db
        counts = lambda: [row["access_count"] for row in db.query("SELECT access_count FROM memories ORDER BY id")]
        before = counts()
        trace = self.system.conversation.read_turn_trace("qq:private:10002", result["reply_id"])
        self.assertEqual(before, counts())
        self.assertEqual(trace["memory_hits"], [{"id": item["id"], "score": item["score"]} for item in baseline["hits"]])
        for key, expected in (("candidate_count", 2), ("would_filter_at_0_18", 1)):
            self.assertIs(type(trace[key]), int)
            self.assertEqual(trace[key], expected)

    def test_counts_respect_existing_prompt_budget_and_question_admission(self):
        text = "一个普通的提问？"
        request = TurnRequest(text)
        context = TurnContext(request)
        plan = ExpressionPlan(("测试表达指导",))
        memories = [{"id": f"fixture-{i}", "type": "user", "source_type": "USER_PROVIDED",
                     "content": chr(0x4E00 + i) * 4000, "summary": f"样本{i}", "confidence": 0.6,
                     "evidence_status": "accepted" if i < 7 else "attribute_missing" if i == 7 else "low_relevance"}
                    for i in range(9)]
        relevance = {item["id"]: 0.5 for item in memories}
        relevance.update({"fixture-0": 0.17999, "fixture-1": 0.18, "fixture-6": 0.1, "fixture-8": 0.1})
        result = CognitionResult(text, text, "UNKNOWN", memories=memories, is_question=True,
                                 language_analysis=LanguageAnalysis(request, (), is_question=True),
                                 memory_relevance=relevance)
        trace = empty_trace()
        engine = self.system.cognition
        args = (text, result, "人格提示", "AWAKE")
        baseline = engine.build_messages(*args, turn_context=context, expression_plan=plan)
        observed = engine.build_messages(*args, turn_context=context, expression_plan=plan, turn_trace=trace)
        self.assertEqual(observed, baseline)
        self.assertIn("样本7", observed[0]["content"])
        self.assertNotIn(memories[6]["content"], observed[0]["content"])
        self.assertNotIn("样本8", observed[0]["content"])
        self.assertEqual(trace["candidate_count"], 7)  # Six excerpts plus the existing partial background.
        self.assertEqual(trace["would_filter_at_0_18"], 1)  # Exact threshold is included; unsent hits do not count.

    def test_local_replies_have_zero_model_candidates(self):
        result = self.system.conversation.handle_input("昨晚我给你说话没？")
        trace = self.system.conversation.read_turn_trace("default", result["reply_id"])
        self.assertFalse(trace["model_called"])
        self.assertEqual((trace["candidate_count"], trace["would_filter_at_0_18"]), (0, 0))
