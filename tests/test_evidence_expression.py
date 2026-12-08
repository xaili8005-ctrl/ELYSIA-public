import unittest
from unittest.mock import patch

from cognition.cognition_engine import Planning
from language.contracts import TurnContext, TurnMessage, TurnRequest
from language.expression import strip_redundant_reference_probe
from model.model_adapter import ModelResponse
from tests.helpers import SystemHarness


class EvidenceExpressionTests(unittest.TestCase):
    def setUp(self):
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system

    def test_candidate_name_does_not_answer_birth_date(self):
        cat = self.harness.write_memory("我家猫叫小白。")
        result = self.system.cognition.analyze("我家猫的出生日期是哪天？")
        self.assertEqual(result.trust_state, "UNKNOWN")
        self.assertFalse(result.evidences)
        self.assertEqual(
            next(memory for memory in result.memories if memory["id"] == cat.id)["evidence_status"],
            "attribute_missing",
        )
        birthday = self.harness.write_memory("我家猫的出生日期是2021年4月18日。")
        result = self.system.cognition.analyze("我家猫的出生日期是哪天？")
        self.assertIn(birthday.id, {item.reference for item in result.evidences})

    def test_current_question_excludes_confirmed_past_conflict(self):
        current = self.harness.write_memory("现在我喜欢喝乌龙茶。")
        old = self.harness.write_memory("以前我喜欢喝绿茶。")
        self.system.memory.register_conflict(current.id, old.id, "历史差异")
        conflict = self.harness.db.query_one("SELECT id FROM memory_conflicts")
        self.system.memory.resolve_conflict(conflict["id"], "复核", "elysia", verified=True)
        result = self.system.cognition.analyze("我现在喜欢喝什么茶？")
        self.assertIn(current.id, {item.reference for item in result.evidences})
        self.assertNotIn(old.id, {item.reference for item in result.evidences})
        self.assertNotEqual(result.trust_state, "CONFLICTED")

    def test_negation_report_quote_and_hypothesis_do_not_trigger_emotion(self):
        for text in (
            "我并不难过，只是在引用书里的话。",
            "我听小雨说她非常生气。",
            "我妹妹今天很害怕。",
            "书里写道：“我很伤心”。",
            "假如我很难过，我就去散步。",
        ):
            with self.subTest(text=text), patch.object(
                self.system.emotion, "apply_event", wraps=self.system.emotion.apply_event,
            ) as emotion:
                self.system.conversation.handle_input(text)
                emotion.assert_called_once_with("neutral", 0.2)
        with patch.object(self.system.emotion, "apply_event", wraps=self.system.emotion.apply_event) as emotion:
            self.system.conversation.handle_input("我不难过，我现在很开心。")
            emotion.assert_called_once_with("praise", 0.7)

    def test_prompt_separates_background_and_respects_brief_request(self):
        self.harness.write_memory("我家猫叫小白。")
        self.system.conversation.handle_input("我们刚才在聊猫。")
        with patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate:
            self.system.conversation.handle_input("简单说，我家猫的出生日期是哪天？")
        prompt = generate.call_args.args[0][0]["content"]
        self.assertIn("attribute_missing", prompt)
        self.assertIn("仅 accepted 可作为本轮证据", prompt)
        self.assertIn("用户要求简短", prompt)
        self.assertIn("自然承接最近一轮", prompt)

    def test_heard_report_keeps_reporter_out_of_fact_memory(self):
        with patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate:
            result = self.system.conversation.handle_input("我听小雨说她非常生气。")
        memory, = result["memories_written"]
        self.assertEqual(memory["source_ref"], "conversation:reported_by:小雨")
        self.assertTrue(self.system.memory.get(memory["id"]).is_context_only)
        self.assertIn("保留报告者与所述人物的区别", generate.call_args.args[0][0]["content"])

    def test_ordinary_statement_does_not_request_uncertainty_clarification(self):
        self.assertEqual(Planning.build("UNCERTAIN", "low", False)["mode"], "converse")
        self.assertEqual(Planning.build("UNKNOWN", "low", True)["mode"], "answer_with_uncertainty")
        with patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate:
            result = self.system.conversation.handle_input("你好呀。")
        prompt = generate.call_args.args[0][0]["content"]
        self.assertEqual(result["plan"]["mode"], "converse")
        self.assertIn("普通分享直接承接，不追问来源、身份或是否继续", prompt)
        self.assertIn("不要用客服式或采访式追问收尾，自然聊天的轻反问、打趣或接梗可以保留", prompt)
        self.assertIn("不要预先声称已经记住、保存、更正或完成写入", prompt)
        self.assertIn("准备、预约、进行中和完成不得互相替换", prompt)
        self.assertFalse(generate.call_args.kwargs["context"]["is_question"])
        self.assertNotIn("目前依据还不充分", result["reply"])

    def test_statement_reply_drops_only_the_trailing_probe(self):
        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "整理完啦。要先休息吗？", "mock", "mock", 0,
        )):
            result = self.system.conversation.handle_input("我刚把资料整理完了。")
        self.assertEqual(result["reply"], "整理完啦。")

        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "可以先休息。你要先休息吗？", "mock", "mock", 0,
        )):
            question = self.system.conversation.handle_input("我该怎么休息？")
        self.assertIn("？", question["reply"])

        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "这是小雨的说法。你认识她吗？", "mock", "mock", 0,
        )):
            reported = self.system.conversation.handle_input("我听小雨说小林不喜欢咖啡。")
        self.assertIn("你认识她吗", reported["reply"])

    def test_established_topic_drops_redundant_reference_probe(self):
        self.system.conversation.handle_input("这件事已经预约了。")
        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "原来是小林做的呀，不过“这件事”是指预约那件，还是另一件事？我这边对不上号，怕会错意。",
            "mock", "mock", 0,
        )) as generate:
            result = self.system.conversation.handle_input("这件事是小林做的。")
        self.assertEqual(result["reply"], "原来是小林做的呀。")
        self.assertIn("近期用户已明确使用同一话题", generate.call_args.args[0][0]["content"])

        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "是小林做的。不过“这件事”到底是哪一件？我这边对不上号。",
            "mock", "mock", 0,
        )):
            question = self.system.conversation.handle_input("这件事是谁做的？")
        self.assertEqual(question["reply"], "是小林做的。")

    def test_reference_cleanup_drops_standalone_probe_and_preserves_agent_confirmation(self):
        context = TurnContext(
            TurnRequest("这件事是谁做的？"),
            (TurnMessage("previous", "user", "这件事已经预约了。", "timestamp"),),
        )
        self.assertEqual(
            strip_redundant_reference_probe(
                "不过“这件事”是指预约那件，还是另一件事？", context,
            ),
            "",
        )
        self.assertEqual(
            strip_redundant_reference_probe("这件事指的是小林吗？", context),
            "这件事指的是小林吗？",
        )

    def test_redundant_reference_probe_preserves_topic_shift_and_real_questions(self):
        self.system.conversation.handle_input("这件事已经预约了。")
        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "那件事还不清楚。不过“那件事”是指预约那件，还是另一件事？",
            "mock", "mock", 0,
        )):
            shifted = self.system.conversation.handle_input("那件事后来怎么样？")
        self.assertIn("不过“那件事”是指预约那件，还是另一件事？", shifted["reply"])

        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "这件事后来发生了什么？",
            "mock", "mock", 0,
        )):
            question = self.system.conversation.handle_input("这件事后来怎么样？")
        self.assertEqual(question["reply"], "这件事后来发生了什么？")

    def test_factual_question_still_explains_insufficient_evidence(self):
        with patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate:
            result = self.system.conversation.handle_input("我家的猫叫什么名字？")
        self.assertEqual(result["plan"]["mode"], "answer_with_uncertainty")
        self.assertTrue(generate.call_args.kwargs["context"]["is_question"])
        self.assertIn("目前依据还不充分", result["reply"])

    def test_expression_forbids_unperformed_actions_and_stage_inflation(self):
        with patch.object(self.system.model, "generate", wraps=self.system.model.generate) as generate:
            self.system.conversation.handle_input("小林去年找过高铁退票入口。")
        prompt = generate.call_args.args[0][0]["content"]
        self.assertIn("不声称检索、核验、写入、执行、联系他人或改变状态", prompt)
        self.assertIn("除非本轮材料明确显示该动作已经发生", prompt)
