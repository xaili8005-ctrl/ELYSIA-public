"""Time recall uses temporary databases only; model calls are stubbed."""
import unittest
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

from tests.helpers import SystemHarness
from core.utils import json_dumps
from language.chat_recall import (
    ChatHistoryQuery, ChatRecallConfig, time_range, guard_reply,
    group_memory_question, is_recall_question, is_time_recall, is_transcript_recall,
)
from language.context import ConversationContextProvider
from language.contracts import TurnContext, TurnRequest, LanguageAnalysis, LanguageClaim
from language.rules import RulesLanguageAnalyzer
from language.turn_trace import guard_grounding


class ChatRecallTests(unittest.TestCase):
    def setUp(self):
        self.h = SystemHarness()
        self.addCleanup(self.h.close)
        self.db = self.h.db
        self.reference = datetime.fromisoformat('2026-11-29T13:39:19+00:00')
        self.provider = ConversationContextProvider(self.db)
        self.counter = 0

    def record(self, text, at, role='user', session='a', **extra):
        self.counter += 1
        ident = f'recall_{self.counter}'
        self.db.execute(
            'INSERT INTO conversation_records (conversation_id,role,content,metadata,created_at) VALUES (?,?,?,?,?)',
            (ident, role, text, json_dumps(dict(session_id=session, **extra)), at),
        )
        return ident

    def context(self, text, session='a'):
        ident = self.record(text, self.reference.isoformat(), session=session)
        return self.provider.build(TurnRequest(text, session, ident))

    def test_requested_phrasings_and_no_memory_even_with_wrong_analyzer(self):
        for text in ('那我昨天晚上我给你说话没', '我们昨晚聊过吗', '前天我说了什么', '上周聊过什么', '你记不记得我说过什么', '我们聊过什么', '聊天记录有吗'):
            with self.subTest(text=text):
                ctx = self.context(text)
                analysis = RulesLanguageAnalyzer().analyze(ctx)
                self.assertTrue(analysis.is_question)
                self.assertTrue(analysis.refers_to_memory)
                self.assertEqual(analysis.claims[0].kind, 'question')
                wrong = LanguageAnalysis(ctx.request, (LanguageClaim(text, text, 0, len(text)),))
                result = self.h.system.cognition.analyze(text, context=ctx, analysis=wrong)
                self.assertEqual(self.h.system.cognition.memory_candidates(text, result), [])

    def test_topic_discussion_is_not_transcript_recall(self):
        for text in ('今天聊天气怎么样？', '我们聊电影吧', '昨天聊工作内容？'):
            with self.subTest(text=text):
                self.assertFalse(is_time_recall(text))
                self.assertFalse(is_transcript_recall(text))
                self.assertFalse(is_recall_question(text))

    def test_group_recall_classifies_colloquial_questions_without_accepting_transcripts(self):
        for text in ("我刚刚在群里说吃什么？", "今天我在群里说了啥？", "群里有谁答应帮忙", "群内几点开会"):
            with self.subTest(text=text):
                self.assertTrue(group_memory_question(text))
        for text in ("今天群聊的原话是什么？", "帮我查群聊天记录", "今天我在群里说了些事。", "昨天我说了啥？"):
            with self.subTest(text=text):
                self.assertFalse(group_memory_question(text))

    def test_group_memory_evidence_allows_storage_caveat_in_both_guards(self):
        query = "今天我在群里说了啥？"
        turn = TurnContext(TurnRequest(query))
        reply = "虽然我没有保存群聊天记录，但我记下你在群里提过喜欢吃开心果巴斯克。"
        self.assertNotEqual(guard_grounding(reply, query, ()), reply)
        self.assertNotEqual(guard_reply(reply, turn), reply)
        self.assertEqual(guard_grounding(reply, query, (), group_memory_recall=True), reply)
        self.assertEqual(guard_reply(reply, turn, group_memory_recall=True), reply)
        unsupported = "我没存群聊原话，但聊天记录已丢失。"
        self.assertNotEqual(guard_grounding(unsupported, query, (), group_memory_recall=True), unsupported)

    def test_grounding_preserves_non_transcript_negatives(self):
        examples = (
            ("查询失败该怎么排查？", "数据库里没有这条记录，建议先检查索引。"),
            ("你看见图片了吗？", "他发来的图片消息我没有收到。"),
            ("这个假说成立吗？", "目前没有证据支持这个假说。"),
            ("日志怎么排查？", "因为检索索引没有更新，日志暂时查不到。"),
        )
        for query, reply in examples:
            with self.subTest(reply=reply):
                trace = {}
                self.assertEqual(guard_grounding(reply, query, (), trace=trace), reply)
                self.assertEqual(trace, {})

    def test_grounding_trace_contains_only_reason_code(self):
        quote = {"status": "found", "sender": "assistant", "text": "合成的引用"}
        for reply, reason in (("那条记录找不到", "record"), ("没有任何依据", "cause")):
            with self.subTest(reason=reason):
                trace = {}
                guarded = guard_grounding(reply, "这里", (), quote, trace=trace)
                self.assertIn("合成的引用", guarded)
                self.assertNotIn(reply, guarded)
                self.assertEqual(trace, {"guard_grounding_reason": reason})

    def test_explicit_memory_command_is_not_suppressed_by_recall_suffix(self):
        text = '请记住我不吃辣，你记得吗'
        ctx = self.context(text)
        self.assertTrue(is_recall_question(text))
        result = self.h.elysia.chat(text, conversation_id='a', message_id=ctx.request.message_id)
        self.assertTrue(result['memories_written'])
        self.assertTrue(any('不吃辣' in item['content'] for item in result['memories_written']))

    def test_colloquial_and_ambiguous_endings(self):
        for ending in ('没', '吗', '了没', '过没', '吧', '呢'):
            text = '你吃饭' + ending
            result = RulesLanguageAnalyzer().analyze(TurnContext(TurnRequest(text)))
            self.assertTrue(result.is_question)
            self.assertEqual(result.claims[0].kind, 'uncertain' if ending in ('吧', '呢') else 'question')

    def test_ranges_and_central_configuration(self):
        config = ChatRecallConfig()
        expected = {
            '昨晚': ('2026-11-28T18:00:00+08:00', '2026-11-29T04:00:00+08:00'),
            '昨天': ('2026-11-28T00:00:00+08:00', '2026-11-29T00:00:00+08:00'),
            '前天': ('2026-11-27T00:00:00+08:00', '2026-11-28T00:00:00+08:00'),
            '今天早上': ('2026-11-29T06:00:00+08:00', '2026-11-29T11:00:00+08:00'),
            '上周三': ('2026-11-18T00:00:00+08:00', '2026-11-19T00:00:00+08:00'),
            '上周': ('2026-11-16T00:00:00+08:00', '2026-11-23T00:00:00+08:00'),
        }
        for text, values in expected.items():
            self.assertEqual(tuple(d.isoformat() for d in time_range(text, self.reference, config)), values)
        custom = replace(config, periods={'早上': (7, 10)})
        self.assertEqual(time_range('今天早上', self.reference, custom)[0].hour, 7)
        for period, (start, end) in config.periods.items():
            lo, hi = time_range('昨天' + period, self.reference, config)
            self.assertEqual((hi-lo).total_seconds(), (end-start)*3600)

    def test_counts_boundaries_excerpts_and_isolation(self):
        for text, at, role, session in [
            ('before', '2026-11-28T09:59:59+00:00', 'user', 'a'),
            ('你好', '2026-11-28T10:06:37+00:00', 'user', 'a'),
            ('晚安', '2026-11-28T14:49:48+00:00', 'assistant', 'a'),
            ('private B', '2026-11-28T12:00:00+00:00', 'user', 'b'),
            ('凌晨好', '2026-11-28T19:59:59+00:00', 'user', 'a'),
            ('outside', '2026-11-28T20:00:00+00:00', 'user', 'a'),
        ]:
            self.record(text, at, role, session)
        self.record('display only', '2026-11-28T12:00:00+00:00', display_only=True)
        query = ChatHistoryQuery(self.db, ChatRecallConfig(excerpt_limit=1, excerpt_chars=1))
        start, end = time_range('昨晚', self.reference, query.config)
        result = query.query('a', start, end)
        self.assertEqual((result['user_count'], result['assistant_count']), (2, 1))
        self.assertEqual(result['first'], '2026-11-28T18:06:37+08:00')
        self.assertEqual(result['last'], '2026-11-29T03:59:59+08:00')
        self.assertTrue(result['truncated'])
        self.assertTrue(result['excerpts'][0]['text_truncated'])
        self.assertEqual(len(result['excerpts']), 1)
        self.assertNotIn('private B', str(result))
        self.assertNotIn('session_id', result)
        ctx = replace(self.context('我们昨晚聊过吗'), chat_recall=result)
        answer = guard_reply('没有可查的东西', ctx)
        self.assertIn('2 条消息', answer)
        self.assertIn('1 条回复', answer)
        self.assertIn('11月29日 03:59:59', answer)
        self.assertNotIn('没有记录', answer)

    def test_queued_assistant_reply_uses_parent_turn_boundary(self):
        first = self.record('first', '2026-11-28T12:00:00+00:00')
        second = self.record('second', '2026-11-28T12:10:00+00:00')
        self.record('reply to first', '2026-11-28T12:05:00+00:00', 'assistant', reply_to=first)
        query = ChatHistoryQuery(self.db)
        lo, hi = time_range('昨天', self.reference, query.config)
        second_rowid = self.db.query_one(
            'SELECT rowid FROM conversation_records WHERE conversation_id = ?', (second,)
        )['rowid']
        result = query.query('a', lo, hi, before_rowid=second_rowid)
        self.assertEqual(result['assistant_count'], 1)

    def test_large_history_is_counted_in_sql_and_excerpts_are_bounded(self):
        for index in range(100):
            self.record(f'message {index}', '2026-11-28T12:00:00+00:00')
        query = ChatHistoryQuery(self.db, ChatRecallConfig(excerpt_limit=5))
        lo, hi = time_range('昨天', self.reference, query.config)
        result = query.query('a', lo, hi)
        self.assertEqual(result['user_count'], 100)
        self.assertEqual(len(result['excerpts']), 5)
        self.assertTrue(result['truncated'])

    def test_utc_midnight_and_zero_result(self):
        self.record('北京时间昨天零点', '2026-11-27T16:00:00+00:00')
        self.record('北京时间今天零点', '2026-11-28T16:00:00+00:00')
        ctx = self.context('昨天我说了什么')
        self.assertEqual(ctx.chat_recall['user_count'], 1)
        answer = guard_reply('乱答', ctx)
        self.assertIn('北京时间昨天零点', answer)
        self.assertNotIn('北京时间今天零点', answer)
        empty = self.context('上周聊过什么')
        self.assertIn('那段时间没有记录', guard_reply('乱答', empty))

    def test_truncated_context_queries_old_records_and_model_injection(self):
        self.record('旧记录', '2026-11-28T12:00:00+00:00')
        for _ in range(16):
            self.record('今天的消息', '2026-11-29T12:00:00+00:00')
        ctx = self.context('那我昨天晚上我给你说话没')
        self.assertTrue(ctx.history_truncated)
        self.assertEqual(ctx.chat_recall['user_count'], 1)
        with patch.object(self.h.system.model, 'generate') as generate:
            result = self.h.elysia.chat(ctx.request.text, conversation_id='a', message_id=ctx.request.message_id)
        generate.assert_not_called()
        self.assertIn('1 条消息', result['reply'])
        self.assertEqual(result['memories_written'], [])
        self.assertEqual(result['model'], 'local-chat-recall')

    def test_non_recall_chat_is_not_modified_by_recall_guards(self):
        ctx = TurnContext(TurnRequest('数据库没有记录怎么办？'))
        reply = '没有记录时应该先检查写入。'
        self.assertEqual(guard_reply(reply, ctx), reply)

    def test_unqueried_failed_and_group_storage_do_not_claim_absence(self):
        ctx = TurnContext(TurnRequest('你记得吗'), history_truncated=True)
        for reply in ('没有记录', '没聊过', '没有可查的东西', '你没有跟我说过话'):
            self.assertIn('我无法核实', guard_reply(reply, ctx))
        with patch.object(self.provider.chat_history, 'query', side_effect=RuntimeError('unavailable')):
            failed = self.context('我们昨晚聊过吗')
        self.assertFalse(failed.chat_recall['queried'])
        self.assertIn('我无法核实', guard_reply('没有记录', failed))
        group = self.context('我们昨晚聊过吗', 'qq:group:123')
        self.assertFalse(group.chat_recall['queried'])

    def test_current_question_and_future_messages_excluded(self):
        self.record('future', '2026-11-29T14:00:00+00:00')
        ctx = self.context('今天我们聊过吗')
        self.assertEqual(ctx.chat_recall['user_count'], 0)

    def test_last_night_at_one_thirty_stops_at_request_time(self):
        self.reference = datetime.fromisoformat('2026-11-29T01:30:00+08:00')
        self.record('昨晚', '2026-11-28T18:00:00+08:00')
        self.record('刚过午夜', '2026-11-29T00:30:00+08:00')
        self.record('还没发生', '2026-11-29T02:00:00+08:00')
        ctx = self.context('我们昨晚聊过吗')
        self.assertEqual(ctx.chat_recall['start'], '2026-11-28T18:00:00+08:00')
        self.assertEqual(ctx.chat_recall['end_exclusive'], '2026-11-29T01:30:00+08:00')
        self.assertEqual(ctx.chat_recall['user_count'], 2)

    def test_time_intent_precedes_optional_analyzer(self):
        ctx = self.context('我们昨晚聊过吗')
        with patch.object(self.h.system.cognition.language.analyzer, 'analyze', side_effect=AssertionError('must not run')):
            result = self.h.system.cognition.language.analyze(ctx)
        self.assertTrue(result.is_question)

    def test_group_queries_require_member_scoped_persistence(self):
        self.record('group A member 1', '2026-11-28T12:00:00+00:00', session='qq:group:1')
        self.record('group A member 2', '2026-11-28T12:01:00+00:00', session='qq:group:1')
        self.record('group B', '2026-11-28T12:00:00+00:00', session='qq:group:2')
        self.record('private', '2026-11-28T12:00:00+00:00', session='qq:private:1')
        query = ChatHistoryQuery(self.db)
        lo, hi = time_range('昨天', self.reference, query.config)
        with self.assertRaisesRegex(ValueError, 'member-scoped'):
            query.query('qq:group:1', lo, hi)
        result = query.query('qq:private:1', lo, hi)
        self.assertEqual(result['user_count'], 1)
        self.assertEqual([e['text'] for e in result['excerpts']], ['private'])

    def test_factual_reply_is_deterministic_and_rejects_fabrication(self):
        self.record('hello', '2026-11-28T12:00:00+00:00')
        ctx = self.context('昨天我们聊过吗')
        expected = guard_reply('wrong', ctx)
        natural = '有呀。' + expected + '另外我还知道一件没发生的事。'
        self.assertEqual(guard_reply(natural, ctx), expected)
        self.assertEqual(guard_reply(expected.replace('1 条消息', '99 条消息'), ctx), expected)

    def test_reported_twenty_turn_fixture_through_conversation_entry(self):
        for index in range(20):
            self.record(f'user {index}', f'2026-11-28T10:06:{index:02}+00:00', session='qq:private:1')
            self.record(f'assistant {index}', f'2026-11-28T14:49:{index:02}+00:00', 'assistant', 'qq:private:1')
        with patch('interaction.conversation_manager.now_iso', return_value=self.reference.isoformat()), patch.object(
            self.h.system.model, 'generate') as generate:
            result = self.h.system.conversation.handle_input('那我昨天晚上我给你说话没', conversation_id='qq:private:1')
        generate.assert_not_called()
        self.assertIn('20 条消息', result['reply'])
        self.assertIn('20 条回复', result['reply'])
        self.assertIn('11月28日 18:06', result['reply'])
        self.assertIn('11月28日 22:49:19', result['reply'])
        self.assertEqual(result['memories_written'], [])


if __name__ == '__main__':
    unittest.main()
