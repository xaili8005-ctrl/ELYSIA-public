import io
import json
import unittest
from unittest.mock import Mock, patch

from language.contracts import TurnContext, TurnMessage, TurnRequest
from language.structured import DeepSeekStructuredExtractor, StructuredLanguageAnalyzer
from memory.memory_types import MemoryCandidate
from model.model_adapter import ModelResponse
from tests.helpers import SystemHarness


def analysis(text, *, kind="statement", subject="user", reporter="", time="", terms=(),
             question=False, clarification=""):
    return {
        "is_question": question, "refers_to_memory": False, "clarification": clarification,
        "reference_terms": list(terms),
        "claims": [{"quote": text, "kind": kind, "subject": subject, "reported_by": reporter,
                    "time": time, "condition": "", "polarity": "negative"}],
    }


class StructuredLanguageTests(unittest.TestCase):
    def setUp(self):
        self.h = SystemHarness()
        self.addCleanup(self.h.close)
        self.say = self.h.system.conversation.handle_input
        self.extractor = Mock()
        self.analyzer = StructuredLanguageAnalyzer(self.extractor)

    def test_history_guides_recall_without_turning_question_into_evidence(self):
        self.say("小白是我家的猫。", conversation_id="a")
        self.say("另一会话提到了小黑。", conversation_id="b")
        self.h.system.language.analyzer = self.analyzer
        text = "它叫什么名字？"
        self.extractor.extract.return_value = analysis(text, terms=("小白",), question=True)
        result = self.say(text, conversation_id="a")
        context = self.extractor.extract.call_args.args[0]
        self.assertFalse(any("小黑" in item.content for item in context.history))
        parsed = self.analyzer.analyze(context)
        self.assertIn("小白", parsed.retrieval_query)
        self.assertEqual(parsed.claims[0].kind, "question")
        self.assertNotEqual(result["language"]["uncertainty_reason"], "needs_clarification")
        memory, = result["memories_written"]
        self.assertTrue(self.h.system.memory.get(memory["id"]).is_context_only)

    def test_complete_statement_survives_unparsed_model_fragments(self):
        text = "顺便说一句，明天要早点出门。"
        self.extractor.extract.return_value = analysis(text, kind="unparsed")
        result = self.analyzer.analyze(self.h.system.language.context(TurnRequest(text)))
        self.assertEqual(result.claims[0].kind, "statement")
        self.assertEqual(result.claims[0].source_text, text)
        self.assertEqual(result.clarifications, ())

    def test_statement_ignores_ungrounded_model_clarification(self):
        text = "我没有难过，只是有点累。"
        self.extractor.extract.return_value = analysis(
            text, kind="statement", clarification="你是想继续聊还是休息？",
        )
        result = self.analyzer.analyze(self.h.system.language.context(TurnRequest(text)))
        self.assertFalse(result.is_question)
        self.assertEqual(result.clarifications, ())
        self.assertEqual(result.claims[0].kind, "statement")

    def test_statement_cannot_become_question_without_question_punctuation(self):
        text = "明天要早点出门。"
        self.extractor.extract.return_value = analysis(
            text, kind="statement", question=True, clarification="你想几点出门？",
        )
        result = self.analyzer.analyze(self.h.system.language.context(TurnRequest(text)))
        self.assertFalse(result.is_question)
        self.assertEqual(result.clarifications, ())
        self.assertEqual(result.claims[0].kind, "statement")

    def test_established_agent_statement_ignores_reference_term_leaking_from_earlier_turn(self):
        history = (
            TurnMessage("old", "user", "这件事已经预约了。", "timestamp"),
            TurnMessage("question", "user", "这件事后来怎么样？", "timestamp"),
        )
        text = "这件事是小林做的。"
        self.extractor.extract.return_value = analysis(
            text, kind="unparsed", terms=("这件事",),
        )
        result = self.analyzer.analyze(TurnContext(TurnRequest(text), history))
        self.assertEqual(result.retrieval_query, text)
        self.assertEqual(result.claims[0].kind, "statement")
        self.assertEqual(result.claims[0].source_text, text)

        self.extractor.extract.return_value = analysis(
            text, kind="unparsed", terms=("这件事",),
        )
        self.h.system.language.analyzer = self.analyzer
        self.say("那件事是另一项安排。")
        shifted = self.say(text)
        memory, = shifted["memories_written"]
        self.assertIn("context:unparsed", memory["tags"])

    def test_established_topic_keeps_other_grounded_reference_terms(self):
        text = "这件事里我家猫叫什么名字？"
        self.extractor.extract.return_value = analysis(
            text, kind="question", terms=("这件事", "小白"), question=True,
        )
        context = TurnContext(TurnRequest(text), (
            TurnMessage("previous", "user", "这件事已经预约了。小白是我家的猫。", "timestamp"),
        ))
        result = self.analyzer.analyze(context)
        self.assertEqual(result.retrieval_query, f"{text} 小白")
        self.assertEqual(result.clarifications, ())

    def test_established_topic_and_missing_reason_are_not_reference_clarifications(self):
        previous = TurnMessage("previous", "user", "这件事已经预约了。", "timestamp")
        self.extractor.extract.return_value = analysis(
            "这件事是谁做的？", question=True, clarification="你指的是哪件事？",
        )
        context = TurnContext(TurnRequest("这件事是谁做的？"), (previous,))
        result = self.analyzer.analyze(context)
        self.assertEqual(result.clarifications, ())

        self.extractor.extract.return_value = analysis(
            "我为什么喜欢喝茶？", question=True, clarification="你为什么喜欢喝茶？",
        )
        result = self.analyzer.analyze(self.h.system.language.context(TurnRequest("我为什么喜欢喝茶？")))
        self.assertEqual(result.clarifications, ())

    def test_pure_question_with_no_claims_accepts_clarification(self):
        self.h.system.language.analyzer = self.analyzer
        text = "她后来去哪里了？"
        response = analysis(text, question=True, clarification="她指的是谁？")
        response["claims"] = []
        self.extractor.extract.return_value = response
        result = self.say(text)
        self.assertFalse(result["language"]["degraded"])
        self.assertEqual(result["language"]["uncertainty_reason"], "needs_clarification")

    def test_detected_person_ambiguity_overrides_model_statement_label(self):
        self.say("小岚在书桌边整理信封，小苓在窗边整理信封。")
        self.h.system.language.analyzer = self.analyzer
        text = "她在哪里整理信封"
        self.extractor.extract.return_value = analysis(text)
        result = self.say(text)
        self.assertEqual(result["trust_state"], "UNCERTAIN")
        self.assertEqual(result["language"]["uncertainty_reason"], "needs_clarification")
        self.assertIn("context:question", result["memories_written"][0]["tags"])

    def test_person_clarification_followup_uses_resolved_question_without_second_model_call(self):
        self.h.system.language.analyzer = self.analyzer
        fact = "小岚在书桌边整理信封，小苓在窗边整理信封。"
        divided = analysis("小岚在书桌边整理信封")
        divided["claims"].extend(analysis("小苓在窗边整理信封")["claims"])
        self.extractor.extract.return_value = divided
        saved = self.say(fact)
        memory, = saved["memories_written"]
        self.assertEqual(memory["content"], fact)
        self.assertFalse(self.h.system.memory.get(memory["id"]).is_context_only)

        self.extractor.extract.return_value = analysis(
            "她在哪里整理信封？", question=True, clarification="她指的是小岚还是小苓？",
        )
        with patch.object(self.h.system.model, "generate", return_value=ModelResponse(
            "你说的“她”是指小岚还是小苓？", "mock", "mock", 0,
        )):
            ambiguous = self.say("她在哪里整理信封？")
        self.assertEqual(ambiguous["trust_state"], "UNCERTAIN")
        self.assertEqual(self.extractor.extract.call_count, 2)

        with patch.object(self.h.system.model, "generate", wraps=self.h.system.model.generate) as generate:
            resolved = self.say("我问的是小苓。")
        self.assertEqual(self.extractor.extract.call_count, 2)
        self.assertEqual(resolved["language"]["provider"], "local-reference")
        self.assertEqual(resolved["trust_state"], "CONFIDENT")
        self.assertIsNone(resolved["language"]["uncertainty_reason"])
        self.assertIn("小苓在哪里整理信封？", generate.call_args.args[0][0]["content"])
        self.assertTrue(any(
            "小苓在窗边整理信封" in item["content"] and item["evidence_status"] == "accepted"
            for item in resolved["memories_used"]
        ))
        memory, = resolved["memories_written"]
        self.assertIn("context:question", memory["tags"])

    def test_unknown_reference_requires_clarification_and_cannot_seed_learning(self):
        self.h.system.language.analyzer = self.analyzer
        text = "她后来去哪里了？"
        self.extractor.extract.return_value = analysis(text, terms=("猜测的名字",), question=True)
        result = self.say(text)
        self.assertEqual(result["language"]["uncertainty_reason"], "needs_clarification")
        self.assertFalse(self.h.system.db.query("SELECT * FROM curiosity_queue"))

    def test_rule_detected_hypothesis_cannot_become_fact(self):
        self.h.system.language.analyzer = self.analyzer
        text = "如果我搬到上海，我会去看展。"
        self.extractor.extract.return_value = analysis("我搬到上海")
        result = self.say(text)
        self.assertIn("context:hypothesis", result["memories_written"][0]["tags"])

    def test_time_clause_remains_context_only_and_quote_preserves_punctuation(self):
        self.h.system.language.analyzer = self.analyzer
        self.extractor.extract.return_value = analysis("我出差的时候不喝酒", time="出差的时候")
        memory, = self.say("我出差的时候不喝酒。")["memories_written"]
        self.assertIn("context:conditional", memory["tags"])
        self.assertEqual(memory["content"], "我出差的时候不喝酒。")

        self.extractor.extract.return_value = analysis("我不喜欢喝浓咖啡")
        memory, = self.say("我不喜欢喝浓咖啡。")["memories_written"]
        self.assertEqual(memory["type"], "user")
        self.assertEqual(memory["content"], "我不喜欢喝浓咖啡。")

    def test_malformed_output_cannot_write_fact(self):
        self.h.system.language.analyzer = self.analyzer
        self.extractor.extract.return_value = analysis("消息里没有的文字")
        result = self.say("我喜欢喝花茶。")
        self.assertTrue(result["language"]["degraded"])
        self.assertIn("context:unparsed", result["memories_written"][0]["tags"])

    def test_clear_new_fact_ignores_unneeded_history_and_keeps_full_user_text(self):
        self.say("以前我喜欢喝绿茶。")
        self.h.system.language.analyzer = self.analyzer
        tea = "现在我喜欢喝白茶。"
        self.extractor.extract.return_value = analysis(tea, terms=("绿茶", "猜来的茶"))
        result = self.say(tea)
        memory, = result["memories_written"]
        self.assertEqual(memory["content"], tea)
        self.assertFalse(self.h.system.memory.get(memory["id"]).is_context_only)
        self.assertIsNone(result["language"]["uncertainty_reason"])

        pet = "我已经领养了一只兔子，它叫杏仁。"
        divided = analysis("我已经领养了一只兔子", terms=("绿茶",))
        divided["claims"].extend(analysis("它叫杏仁")["claims"])
        self.extractor.extract.return_value = divided
        memory, = self.say(pet)["memories_written"]
        self.assertEqual(memory["content"], pet)
        self.assertFalse(self.h.system.memory.get(memory["id"]).is_context_only)

        dependent = "现在我喜欢喝你刚才说的茶。"
        self.extractor.extract.return_value = analysis(dependent, terms=("绿茶",))
        memory, = self.say(dependent)["memories_written"]
        self.assertIn("context:unparsed", memory["tags"])

    def test_explicit_agent_statement_survives_model_fragmentation_and_answers_question(self):
        self.say("这件事已经预约了。")
        self.h.system.language.analyzer = self.analyzer
        text = "这件事是小林做的。"
        fragmented = analysis("这件事", kind="unparsed")
        fragmented["claims"].extend(analysis("是小林做的", kind="unparsed")["claims"])
        self.extractor.extract.return_value = fragmented
        for item in ("事", "是", "林"):
            self.h.system.memory.write(MemoryCandidate(
                content=f"{item}的独立干扰记录。", mem_type="episodic",
                source_type="USER_PROVIDED", confidence=0.6,
            ))
        saved = self.say(text)
        memory, = saved["memories_written"]
        self.assertEqual(memory["content"], text)
        self.assertFalse(self.h.system.memory.get(memory["id"]).is_context_only)
        self.assertEqual(saved["trust_state"], "CONFIDENT")
        self.assertIsNone(saved["language"]["uncertainty_reason"])

        self.extractor.extract.return_value = analysis(
            "这件事是谁做的？", question=True, terms=("这件事",),
        )
        answered = self.say("这件事是谁做的？")
        self.assertEqual(answered["trust_state"], "CONFIDENT")
        self.assertTrue(any(item["content"] == text and item["evidence_status"] == "accepted"
                            for item in answered["memories_used"]))

    def test_explicit_memory_analyzes_payload_with_original_source_offsets(self):
        self.h.system.language.analyzer = self.analyzer
        prefix = "请记住："
        payload = "我家的猫叫栗栗。"
        self.extractor.extract.return_value = analysis(payload)
        result = self.say(prefix + payload)
        self.assertEqual(self.extractor.extract.call_args.args[0].request.text, payload)
        self.assertFalse(result["language"]["degraded"])
        memory, = result["memories_written"]
        evidence = json.loads(memory["evidence"][0])
        self.assertEqual(evidence["source_start"], len(prefix))
        self.assertEqual(evidence["source_end"], len(prefix + payload))
        self.assertEqual(evidence["source_text"], payload)
        self.assertEqual(memory["content"], payload)
        self.assertEqual(result["model"], "local-memory")
        self.extractor.extract.return_value = analysis("猫叫栗栗")
        partial = self.say(prefix + payload)
        memory, = partial["memories_written"]
        self.assertIn("context:unparsed", memory["tags"])
        self.assertEqual(memory["content"], payload)
        self.assertIn("还不能作为确定信息", partial["reply"])

    def test_transport_uses_json_without_web_tools_or_internal_ids(self):
        from dataclasses import replace
        from language.contracts import TurnContext, TurnMessage, TurnRequest

        cfg = replace(self.h.settings, offline=False, model_api_key="test-key", web_search_enabled=True)
        extractor = DeepSeekStructuredExtractor(cfg)
        context = TurnContext(TurnRequest("猫叫什么？", "session-id", "current-id"), (
            TurnMessage("previous-id", "user", "小白是猫。", "timestamp", ("memory-id",)),
        ))
        payload = {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}]}
        with patch("model.model_adapter.OpenAICompatibleAdapter._open",
                   return_value=io.BytesIO(json.dumps(payload).encode())) as send:
            self.assertEqual(extractor.extract(context, {}, timeout_seconds=8, max_retries=0), {"ok": True})
        request = send.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(send.call_args.kwargs["timeout"], 8)
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertNotIn("tools", body)
        data = json.loads(body["messages"][1]["content"])
        self.assertEqual(data["history"], [{"role": "user", "content": "小白是猫。"}])
        self.assertEqual(data["current"], "猫叫什么？")


if __name__ == "__main__":
    unittest.main()
