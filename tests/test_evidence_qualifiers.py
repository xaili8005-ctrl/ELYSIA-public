import unittest
from unittest.mock import patch

from cognition.cognition_engine import _recorded_after
from cognition.evidence_fit import evidence_exclusion
from tests.helpers import SystemHarness


class EvidenceQualifierTests(unittest.TestCase):
    def setUp(self):
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)

    def assess(self, query, text):
        return evidence_exclusion(query, self.harness.write_memory(text, mem_type="episodic"))

    def test_question_reply_uses_only_admitted_memory(self):
        booked = "小白已预约下周一接种疫苗。"
        completed = "小白已经接种了疫苗。"
        query = "我给小白预约的疫苗已经打了吗？"
        cognition = self.harness.system.cognition
        self.harness.write_memory(booked, mem_type="episodic")
        for supported in (False, True):
            if supported:
                self.harness.write_memory(completed, mem_type="episodic")
            result = cognition.analyze(query)
            prompt = cognition.build_messages(query, result, "", "awake")[0]["content"]
            self.assertTrue(any(item["content"] == booked for item in result.memories))
            self.assertIn("仅供背景，所问属性缺失：", prompt)
            self.assertIn(booked, prompt)
            self.assertEqual(completed in prompt, supported)
            reply = self.harness.elysia.chat(query, conversation_id=str(supported))["reply"]
            self.assertNotIn(booked, reply)
            self.assertEqual(completed in reply, supported)

    def test_followup_labels_evidence_added_after_previous_reply_in_same_session(self):
        query = "我给小白预约的疫苗已经打了吗？"
        completed = "小白已经接种了疫苗。"
        system = self.harness.system
        self.harness.write_memory("小白已预约下周一接种疫苗。", mem_type="episodic")
        system.conversation.handle_input(query, conversation_id="qq:private:test")
        self.harness.write_memory(completed, mem_type="episodic")

        with patch.object(system.model, "generate", wraps=system.model.generate) as generate:
            system.conversation.handle_input(query, conversation_id="desktop")
            first_prompt = generate.call_args.args[0][0]["content"]
            system.conversation.handle_input(query, conversation_id="qq:private:test")
            followup_prompt = generate.call_args.args[0][0]["content"]
            system.conversation.handle_input(query, conversation_id="qq:private:test")
            repeat_prompt = generate.call_args.args[0][0]["content"]

        marker = f"{completed}（USER_PROVIDED；此记录在本会话上一条回复写入后才写入）"
        self.assertNotIn(marker, first_prompt)
        self.assertIn(marker, followup_prompt)
        self.assertNotIn(marker, repeat_prompt)

    def test_evidence_write_order_handles_old_and_invalid_timestamps(self):
        reply = "2026-11-25T12:00:00+00:00"
        self.assertTrue(_recorded_after("2026-11-25T20:00:01+08:00", reply))
        self.assertFalse(_recorded_after("2026-11-25T12:00:00.500000+00:00", reply))
        self.assertFalse(_recorded_after("2026-11-25T12:00:01", reply))
        self.assertFalse(_recorded_after("invalid", reply))
        self.assertTrue(_recorded_after(
            "2026-11-25T12:00:00.800000+00:00", "2026-11-25T12:00:00.500000+00:00",
        ))

    def test_same_name_requires_matching_qualifier_and_relation_together(self):
        query = "设计部的陈雨住在哪里？"
        self.assertEqual(self.assess(query, "销售部的陈雨住在杭州。"), "subject_unverified")
        self.assertEqual(
            self.assess(query, "设计部的陈雨刚来报到。销售部的陈雨住在杭州。"),
            "attribute_missing",
        )
        self.assertIsNone(self.assess(query, "设计部陈雨住在南京。"))

    def test_location_question_requires_the_named_subject_and_a_place(self):
        query = "小苓在哪里整理信封？"
        self.assertEqual(
            self.assess(query, "小岚在书桌边整理信封，小苓在窗边整理信封。"), None,
        )
        self.assertEqual(self.assess(query, "小岚在书桌边整理信封。"), "subject_unverified")
        self.assertEqual(self.assess(query, "小苓正在整理信封。"), "attribute_missing")

    def test_current_time_is_scoped_to_the_assertion(self):
        query = "我现在喜欢喝什么茶？"
        self.assertEqual(self.assess(query, "我喜欢喝绿茶。"), "current_time_unverified")
        self.assertEqual(self.assess(query, "我现在想起以前喜欢喝绿茶。"), "historical_state")
        self.assertIsNone(self.assess(query, "以前我喜欢喝绿茶。目前，我喜欢喝白茶。"))
        self.assertIsNone(self.assess("我以前喜欢喝什么茶？", "以前我喜欢喝绿茶。"))
        self.assertEqual(self.assess("我以前喜欢喝什么茶？", "现在我喜欢喝白茶。"), "past_time_unverified")
        self.assertEqual(
            self.assess("目前她周末去哪儿上课？", "去年小雨周末去社区中心学画画。"),
            "historical_state",
        )

    def test_completion_requires_an_outcome_and_allows_explicit_negative(self):
        surgery = "我家猫做完绝育了吗？"
        self.assertEqual(self.assess(surgery, "我家猫已经预约了绝育手术。"), "attribute_missing")
        self.assertIsNone(self.assess(surgery, "我家猫还没做绝育。"))
        self.assertIsNone(self.assess(surgery, "我家猫绝育手术已完成。"))
        ticket = "小雨取消火车票了吗？"
        self.assertEqual(self.assess(ticket, "小雨在找火车票的退票入口。"), "attribute_missing")
        self.assertIsNone(self.assess(ticket, "小雨已退了火车票。"))
        shot = "我给小白预约的疫苗已经打了吗？"
        self.assertEqual(self.assess(shot, "小白已预约下周一接种疫苗。"), "attribute_missing")
        self.assertIsNone(self.assess(shot, "小白已经接种了疫苗。"))

    def test_ticket_status_requires_same_occurrence(self):
        self.assertEqual(
            self.assess("小雨取消火车票了吗？", "小雨去年已经退了火车票。"),
            "event_reference_unverified",
        )
        self.assertIsNone(self.assess("小雨去年取消火车票了吗？", "小雨去年已经退了火车票。"))
        query = "小雨11月25日的G123取消火车票了吗？"
        for unrelated in (
            "小雨11月24日的G123已经退了火车票。",
            "小雨11月25日的G456已经退了火车票。",
            "小雨的G123已经退了火车票。",
            "小雨在找火车票的退票入口。",
        ):
            with self.subTest(unrelated=unrelated):
                self.assertEqual(self.assess(query, unrelated), "event_reference_unverified")
        self.assertIsNone(self.assess(query, "小雨11月25号的G123还没退火车票。"))
        self.assertEqual(
            self.assess("小雨上周五取消火车票了吗？", "小雨上周一已经退了火车票。"),
            "event_reference_unverified",
        )

    def test_unmatched_ticket_status_keeps_reply_uncertain_until_matching_evidence(self):
        query = "小雨取消火车票了吗？"
        old = "小雨去年已经退了火车票。"
        self.harness.write_memory(old, mem_type="episodic")
        system = self.harness.system
        with patch.object(system.model, "generate", wraps=system.model.generate) as generate:
            uncertain = system.conversation.handle_input(query)
            prompt = generate.call_args.args[0][0]["content"]
        self.assertEqual(uncertain["trust_state"], "UNCERTAIN")
        self.assertEqual(uncertain["language"]["uncertainty_reason"], "needs_clarification")
        self.assertNotIn(old, prompt)
        self.assertIn("同一张票", prompt)

        self.harness.write_memory("小雨已经退了这张火车票。", mem_type="episodic")
        confirmed = system.conversation.handle_input(query)
        self.assertEqual(confirmed["trust_state"], "CONFIDENT")

    def test_edition_and_closing_time_do_not_use_neighboring_fields(self):
        book = "《海风日记》的第2卷卖多少钱？"
        self.assertEqual(self.assess(book, "《海风日记》的第一卷定价三十元。"), "part_unverified")
        self.assertIsNone(self.assess(book, "《海风日记》的第二卷定价三十五元。"))
        closing = "你记得青禾图书馆的闭馆具体时间吗？"
        self.assertEqual(self.assess(closing, "青禾图书馆上午九点开放。"), "attribute_missing")
        self.assertIsNone(self.assess(closing, "青禾图书馆晚上九点闭馆。"))

    def test_open_question_requires_a_direct_answer_relation(self):
        query = "这件事后来怎么样？"
        self.assertEqual(self.assess(query, "这件事已经预约了。"), "attribute_missing")
        self.assertEqual(self.assess(query, "这件事正在处理。"), "attribute_missing")
        self.assertIsNone(self.assess(query, "这件事最后失败了。"))
        self.assertEqual(self.assess("我为什么喜欢喝茶？", "我喜欢喝茶。"), "attribute_missing")

    def test_open_outcome_does_not_promote_background_to_confident(self):
        query = "这件事后来怎么样？"
        background = "这件事已经预约了。"
        self.harness.write_memory(background, mem_type="episodic")
        cognition = self.harness.system.cognition
        result = cognition.analyze(query)
        self.assertEqual(result.trust_state, "UNKNOWN")
        self.assertFalse(result.evidences)
        self.assertEqual(
            next(item for item in result.memories if item["content"] == background)["evidence_status"],
            "attribute_missing",
        )
        prompt = cognition.build_messages(query, result, "", "awake")[0]["content"]
        self.assertIn("仅供背景，所问属性缺失", prompt)

        self.harness.write_memory("这件事最后失败了。", mem_type="episodic")
        supported = cognition.analyze(query)
        self.assertEqual(supported.trust_state, "CONFIDENT")
        self.assertTrue(any("最后失败" in item.claim for item in supported.evidences))

    def test_who_did_it_requires_an_explicit_agent_relation(self):
        query = "这件事是谁做的？"
        self.assertEqual(self.assess(query, "小林是这件事的负责人。"), "attribute_missing")
        self.assertIsNone(self.assess(query, "这件事由小林负责。"))
        self.assertIsNone(self.assess(query, "这件事是小林做的。"))

    def test_first_person_questions_cannot_use_another_persons_fact(self):
        query = "我叫什么名字？"
        self.assertEqual(self.assess(query, "小白是我家的猫。"), "subject_unverified")
        self.assertIsNone(self.assess(query, "我叫小林。"))
        birthday = "我的出生日期是哪天？"
        self.assertEqual(self.assess(birthday, "小白出生于2021年4月18日。"), "subject_unverified")
        self.assertIsNone(self.assess(birthday, "我出生于2001年4月18日。"))
        self.assertEqual(self.assess("我负责什么？", "小林负责设计。"), "subject_unverified")
        self.assertIsNone(self.assess("我负责什么？", "我负责设计。"))

    def test_possessed_subject_requires_same_owner_and_entity(self):
        query = "我家猫的出生日期是哪天？"
        self.assertEqual(
            self.assess(query, "小雨家的猫出生于2021年4月18日。"),
            "subject_unverified",
        )
        self.assertEqual(
            self.assess(query, "我出生于2001年4月18日。"),
            "subject_unverified",
        )
        self.assertIsNone(self.assess(query, "我家的猫出生于2021年4月18日。"))
        self.assertEqual(
            self.assess("我家猫做完绝育了吗？", "小雨家的猫已经做完绝育。"),
            "subject_unverified",
        )

    def test_generic_named_subject_does_not_use_same_name_drift(self):
        query = "陈雨住在哪里？"
        self.assertEqual(self.assess(query, "小林住在南京。"), "subject_unverified")
        self.assertIsNone(self.assess(query, "陈雨住在南京。"))
        self.assertIsNone(self.assess("那本书是谁写的？", "《雨巷札记》的作者是周作人。"))

    def test_common_field_aliases_accept_direct_values(self):
        self.assertIsNone(self.assess("我的成绩是多少？", "我的成绩是九十五分。"))
        self.assertIsNone(self.assess("这本书的类型是什么？", "这本书是科幻小说。"))
        self.assertIsNone(self.assess("它的名字是什么？", "它叫杏仁。"))
        self.assertIsNone(self.assess("我喜欢喝焙火乌龙吗？", "我不喜欢喝焙火乌龙。"))
        self.assertEqual(self.assess("我为什么喜欢喝茶？", "我喜欢喝茶。"), "attribute_missing")
        self.assertEqual(self.assess("我为什么喜欢喝咖啡？", "我喜欢喝咖啡。"), "attribute_missing")
