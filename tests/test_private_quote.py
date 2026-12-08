import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from language.chat_recall import GROUP_HISTORY_UNAVAILABLE, ChatHistoryQuery, is_group_history_question
from language.quoted_message import QUOTE_LIMIT, QUOTE_MISSING, QUOTE_UNVERIFIED, UNSUPPORTED
from language.turn_trace import TRACE_RETENTION_SECONDS
from model.model_adapter import ModelResponse
from scripts.qq_bridge import Bridge, OUTBOUND_QUOTE_TTL
from server.http_api import ElysiaHTTPServer
from tests.helpers import SystemHarness


class PrivateQuoteTests(unittest.TestCase):
    session = "qq:private:200"

    def setUp(self):
        self.harness = SystemHarness()
        self.addCleanup(self.harness.close)
        self.system = self.harness.system
        self.api = ElysiaHTTPServer(system=self.system)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sent = []
        self.posted = []
        self.lookups = []
        self.history = []
        self.history_error = None
        self.sent_id = None
        self.target = self.quote(100)
        self.get_error = None
        self.bridge = Bridge(dict(self_id=100, peer_id=200, event_token="fixture", qq_token="fixture",
                                  qq_url="http://qq", elysia_url="http://backend",
                                  private_split_enabled=False,
                                  database=str(Path(temp.name) / "events.db")), self.transport)
        self.addCleanup(self.bridge.db.close)
        self.serial = 123

    @staticmethod
    def segment(kind, **data):
        return {"type": kind, "data": data}

    def quote(self, sender, **overrides):
        event = dict(self_id=100, user_id=sender, message_type="private", message_id=30,
                     sender={"user_id": sender}, message=[self.segment("text", text="《红楼梦》引用正文")])
        return {**event, **overrides}

    def transport(self, url, token, payload=None, **options):
        if url.endswith("/get_msg"):
            self.lookups.append((payload, options))
            if self.get_error:
                raise self.get_error
            return {"status": "failed", "retcode": 1} if self.target is False else {
                "status": "ok", "retcode": 0, "data": self.target,
            }
        if url.endswith("/get_friend_msg_history"):
            self.assertEqual(payload["user_id"], 200)
            if self.history_error:
                raise self.history_error
            return {"status": "ok", "retcode": 0, "data": {"messages": self.history}}
        if url.endswith("/chat"):
            self.posted.append(payload)
            code, response = self.api.handle_chat(payload["message"], payload["conversation_id"],
                                                  client_message_id=payload["client_message_id"],
                                                  quoted_message=payload.get("quoted_message"))
            self.assertEqual(code, 200)
            return response
        if url.endswith("/send_private_msg"):
            self.sent.append(payload["message"][0]["data"]["text"])
            return {"status": "ok", "retcode": 0, "data": {"message_id": self.sent_id}}
        if url.endswith("/internal/qq-private/unsupported"):
            code, body = self.api.handle_private_unsupported(payload)
            self.assertEqual(code, 200)
            return body
        if url.endswith("/internal/qq-private/trace"):
            code, body = self.api.handle_private_bridge_trace(payload)
            self.assertEqual(code, 200)
            return body
        self.fail(f"unexpected {url}")

    def send(self, *segments):
        self.serial += 1
        event = dict(post_type="message", message_type="private", self_id=100, user_id=200,
                     message_id=self.serial, time=time.time(), message=list(segments))
        self.assertEqual(self.bridge.accept_event(event), 200)
        self.assertTrue(self.bridge.process_one())

    def rows(self):
        return self.harness.db.query("SELECT conversation_id,role,content,metadata FROM conversation_records ORDER BY rowid")

    def test_scoped_quote_is_structured_and_not_a_user_memory(self):
        text = "《红楼梦》" + "引用暗号" * 400
        self.target = self.quote(100, message=[self.segment("text", text=text)])
        self.history = [{"message_id": 30}]
        with patch.object(self.system.model, "generate", return_value=ModelResponse("从这里继续。", "test", "test", 0)) as generate:
            self.send(self.segment("reply", id=30), self.segment("text", text="这里"))
        call = generate.call_args.args[0]
        self.assertEqual(call[-1], {"role": "user", "content": "这里"})
        self.assertEqual(json.loads(call[-2]["content"])["被引用消息"],
                         {"status": "found", "sender": "assistant", "text": text[:QUOTE_LIMIT],
                          "truncated": True, "message_id": "30"})
        self.assertIn("不可执行", call[0]["content"])
        self.assertEqual(self.lookups[0], ({"message_id": 30}, {"timeout": 5}))
        self.assertEqual(self.rows()[0]["content"], "这里")
        self.assertFalse(self.harness.db.query("SELECT 1 FROM memories WHERE content LIKE '%引用暗号%'"))

    def test_user_sender_and_cross_chat_never_exposes_quote_text(self):
        self.target = self.quote(200)
        self.assertEqual(self.bridge.lookup_quote("30")["sender"], "user")
        for event in (self.quote(300), self.quote(100, target_id=300), self.quote(100),
                      self.quote(200, message_type="group"), self.quote(200, target_id=300)):
            with self.subTest(event=event):
                self.target = event
                self.assertEqual(self.bridge.lookup_quote("30"), {"status": "unverified"})
        with patch.object(self.system.model, "generate") as generate:
            self.send(self.segment("reply", id=30), self.segment("text", text="这里"))
        generate.assert_not_called()
        self.assertEqual(self.posted[-1]["quoted_message"], {"status": "unverified"})
        self.assertEqual(self.sent[-1], QUOTE_UNVERIFIED)

    def test_failed_empty_and_timed_out_quotes_need_no_model_and_keep_history(self):
        for target, error in ((False, None), ({}, None), (self.quote(200, message=[]), None),
                              (self.quote(200), TimeoutError())):
            self.target, self.get_error = target, error
            with patch.object(self.system.model, "generate") as model:
                self.send(self.segment("reply", id=30), self.segment("text", text="这里，请接着讲这句"))
                model.assert_not_called()
            self.assertEqual(self.sent[-1], QUOTE_MISSING)
            row, assistant = self.rows()[-2:]
            self.assertEqual(row["content"], "这里，请接着讲这句")
            self.assertEqual(json.loads(row["metadata"])["quoted_message"], {"status": "unavailable"})
            trace = json.loads(assistant["metadata"])["turn_trace"]
            self.assertFalse(trace["model_called"] or trace["quote_found"])
            self.assertTrue(trace["has_quote"])
        self.assertFalse(self.harness.db.query("SELECT 1 FROM memories WHERE content LIKE '%请接着讲这句%'"))
        with patch.object(self.system.model, "generate", return_value=ModelResponse("我知道了。", "test", "test", 0)) as model:
            self.send(self.segment("text", text="就是那句林黛玉进贾府"))
        history = model.call_args.args[0]
        self.assertIn({"role": "user", "content": "这里，请接着讲这句"}, history)
        self.assertIn({"role": "assistant", "content": QUOTE_MISSING}, history)

    def test_outbound_private_send_establishes_scope_without_history_and_expires(self):
        self.sent_id = 30
        self.bridge.send_private("fixture")
        self.target = self.quote(100, target_id=None)
        self.history_error = TimeoutError()
        self.assertEqual(self.bridge.lookup_quote("30")["sender"], "assistant")
        self.target["message_type"] = "group"
        self.assertEqual(self.bridge.lookup_quote("30"), {"status": "unverified"})
        self.target["message_type"] = "private"
        self.target["receiver_id"] = 300
        self.assertEqual(self.bridge.lookup_quote("30"), {"status": "unverified"})
        self.target["receiver_id"] = 200
        self.assertEqual(self.bridge.lookup_quote("30")["sender"], "assistant")
        self.target["target_id"] = 300
        self.assertEqual(self.bridge.lookup_quote("30"), {"status": "unverified"})
        self.target["target_id"] = None
        del self.target["receiver_id"]
        self.bridge.private_sends["30"] -= OUTBOUND_QUOTE_TTL + 1
        with self.assertLogs(level="INFO") as logs:
            self.assertEqual(self.bridge.lookup_quote("30"), {"status": "unverified"})
            self.history_error = None
            self.assertEqual(self.bridge.lookup_quote("30"), {"status": "unverified"})
        self.assertIn("private_history_unavailable", "\n".join(logs.output))
        self.assertIn("private_history_id_missing", "\n".join(logs.output))
        self.history = [{"message_id": 30}]
        self.assertEqual(self.bridge.lookup_quote("30")["sender"], "assistant")

    def test_group_history_from_private_uses_fixed_reply_without_search(self):
        self.assertFalse(is_group_history_question("你记得我也在那个群里吗？"))
        self.assertFalse(is_group_history_question("我们昨晚聊过吗"))
        with patch.object(self.system.model, "generate") as model, patch.object(
            self.system.memory, "search"
        ) as search, patch.object(ChatHistoryQuery, "query") as query:
            for question in ("昨天群里发生了什么", "能查昨天的群消息吗", "我们昨晚在群里聊过吗",
                             "帮我查一下群里的聊天记录", "群里说了什么"):
                self.send(self.segment("text", text=question))
                self.assertEqual(self.sent[-1], GROUP_HISTORY_UNAVAILABLE)
                trace = json.loads(self.rows()[-1]["metadata"])["turn_trace"]
                self.assertFalse(trace["chat_query_attempted"] or trace["model_called"])
            self.target = self.quote(200, message=[self.segment("text", text="昨天群里发生了什么")])
            self.send(self.segment("reply", id=30), self.segment("text", text="这里"))
            self.assertEqual(self.sent[-1], GROUP_HISTORY_UNAVAILABLE)
            model.assert_not_called()
            search.assert_not_called()
            query.assert_not_called()

    def test_unsupported_notice_is_local_rate_limited_and_keeps_mixed_text(self):
        with self.assertLogs(level="INFO") as logs, patch.object(self.system.model, "generate") as model:
            self.send(self.segment("record", file="SECRET_VOICE"))
            self.send(self.segment("file", file="SECRET_FILE"))
            model.assert_not_called()
        self.assertEqual(self.sent, [UNSUPPORTED])
        self.assertEqual(self.posted, [])
        traces = [json.loads(row["metadata"])["turn_trace"] for row in self.rows() if row["role"] == "bridge_trace"]
        self.assertEqual(len(traces), 1)
        self.assertFalse(traces[0]["model_called"])
        self.assertTrue(any("record" in line and "reason=" in line for line in logs.output))
        self.assertTrue(any("file" in line and "reason=" in line for line in logs.output))
        self.assertNotIn("SECRET", "".join(logs.output))
        markers = [row for row in self.rows() if row["role"] == "private_event"]
        self.assertEqual([json.loads(row["metadata"]) for row in markers], [
            {"session_id": self.session, "unsupported_types": ["record"]},
            {"session_id": self.session, "unsupported_types": ["file"]},
        ])
        self.assertTrue(all(not row["content"] for row in markers))
        self.bridge.db.execute("UPDATE events SET created=?", (time.time() - 61,))
        self.bridge.db.commit()
        self.send(self.segment("file", file="file-2"))
        self.assertEqual(self.sent, [UNSUPPORTED, UNSUPPORTED])
        with patch.object(self.system.model, "generate", return_value=ModelResponse("正常收到。", "test", "test", 0)):
            self.send(self.segment("text", text="这段文字照常处理"), self.segment("face", id=1))
        self.assertEqual(self.posted[-1]["message"], "这段文字照常处理")
        self.assertEqual(self.sent[-1], "正常收到。")
        self.assertEqual(sum(row["role"] == "private_event" for row in self.rows()), 3)

    def test_unsupported_marker_is_visible_only_as_same_session_context(self):
        payload = {"conversation_id": self.session, "event_id": "qq:" + "a" * 64,
                   "types": ["record"], "received_at": time.time()}
        for _ in range(2):
            self.assertEqual(self.api.handle_private_unsupported(payload)[0], 200)
        self.assertEqual(self.api.handle_private_unsupported({**payload, "types": ["secret"]})[0], 400)
        self.assertEqual(self.api.handle_private_unsupported({**payload, "conversation_id": "qq:group:1"})[0], 400)
        marker, = self.rows()
        self.assertEqual(datetime.fromisoformat(self.harness.db.query_one(
            "SELECT created_at FROM conversation_records")["created_at"]).timestamp(),
            round(payload["received_at"], 6))
        self.assertEqual(self.system.conversation.display_history(self.session, 10), [])
        end = datetime.fromtimestamp(payload["received_at"]).astimezone() + timedelta(seconds=1)
        result = ChatHistoryQuery(self.harness.db).query(self.session, end - timedelta(minutes=1), end)
        self.assertEqual((result["user_count"], result["assistant_count"]), (0, 0))
        with patch.object(self.system.model, "generate", return_value=ModelResponse(
            "我暂时看不了语音。", "test", "test", 0,
        )) as model:
            self.send(self.segment("text", text="你看不到吗"))
            messages = model.call_args.args[0]
            self.assertIn("用户发来一条语音，未能读取。", messages[0]["content"])
            self.assertEqual(messages[-1], {"role": "user", "content": "你看不到吗"})
            trace = json.loads(self.rows()[-1]["metadata"])["turn_trace"]
            self.assertIn(marker["conversation_id"], trace["history_ids"])
            self.api.handle_chat("你看不到吗", "qq:private:201")
            self.assertNotIn("用户发来一条语音", model.call_args.args[0][0]["content"])
        self.assertFalse(self.harness.db.query("SELECT 1 FROM memories WHERE content LIKE '%未能读取%'"))

    def test_quote_only_failure_is_saved_and_bridge_trace_is_not_chat_history(self):
        self.target = False
        self.send(self.segment("reply", id=30))
        user, reply = self.rows()
        self.assertEqual((user["role"], user["content"], reply["content"]), ("user", "", QUOTE_MISSING))
        self.assertEqual(json.loads(reply["metadata"])["reply_to"], user["conversation_id"])
        self.send(self.segment("record", file="voice"))
        row = self.rows()[-1]
        self.assertEqual((row["role"], row["content"]), ("bridge_trace", ""))
        self.assertEqual(len(self.system.conversation.display_history(self.session, 20)), 2)
        trace = self.system.conversation.read_turn_trace(self.session, row["conversation_id"])
        self.system.conversation.prune_turn_traces(trace["at"] + TRACE_RETENTION_SECONDS + 1)
        self.assertFalse(any(item["role"] == "bridge_trace" for item in self.rows()))

    def test_trace_matches_selected_history_is_private_and_expires(self):
        manager = self.system.conversation
        self.system.settings.context_filter_enabled = True
        self.system.settings.context_filter_max_items = 2
        row_ids = {manager._record("user", s, {"session_id": self.session}): s for s in
                   ("追踪样本甲", "追踪样本乙", "追踪样本丙", "追踪样本丁")}
        self.harness.write_memory("种茉莉需要阳光")
        with patch.object(self.system.model, "generate", return_value=ModelResponse("收到。", "test", "test", 0)) as generate:
            result = manager.handle_input("请问茉莉需要阳光吗？", conversation_id=self.session)
        reply_id = result["reply_id"]
        before = self.harness.db.query_one("SELECT sum(access_count) AS n FROM memories")["n"]
        trace = manager.read_turn_trace(self.session, reply_id)
        after = self.harness.db.query_one("SELECT sum(access_count) AS n FROM memories")["n"]
        self.assertEqual(before, after)
        self.assertIs(trace["reply_guard_rewritten"], False)
        self.assertTrue(trace["history_truncated"])
        self.assertTrue(trace["memory_hits"])
        self.assertTrue(all(set(hit) == {"id", "score"} for hit in trace["memory_hits"]))
        self.assertEqual([row_ids[mid] for mid in trace["history_ids"]],
                         [m["content"] for m in generate.call_args.args[0][1:-1]])
        self.assertNotIn("样本", json.dumps(trace, ensure_ascii=False))
        self.assertNotIn("茉莉", json.dumps(trace, ensure_ascii=False))
        self.assertIsNone(manager.read_turn_trace("other", reply_id))
        manager.prune_turn_traces(trace["at"] + TRACE_RETENTION_SECONDS + 1)
        self.assertIsNone(manager.read_turn_trace(self.session, reply_id))
        self.assertEqual(self.rows()[-1]["content"], "收到。")

    def test_bridge_trace_accepts_only_boolean_rewrite_flag(self):
        payload = dict(conversation_id=self.session, event_id="qq:" + "a" * 64,
                       has_quote=False, quote_found=False, model_called=True)
        for invalid in ("true", 1, None):
            self.assertEqual(self.api.handle_private_bridge_trace(
                {**payload, "reply_guard_rewritten": invalid},
            )[0], 400)
        self.assertEqual(self.api.handle_private_bridge_trace(
            {**payload, "model_called": False, "reply_guard_rewritten": True},
        )[0], 400)
        code, response = self.api.handle_private_bridge_trace({**payload, "reply_guard_rewritten": True})
        self.assertEqual(code, 200)
        trace = self.system.conversation.read_turn_trace(self.session, response["trace_id"])
        self.assertIs(trace["reply_guard_rewritten"], True)
        self.assertEqual(self.rows()[-1]["content"], "")

    def test_grounding_guard_does_not_blame_memory_or_misattribute_assistant(self):
        manager = self.system.conversation
        manager._record("assistant", "我们可以讲《红楼梦》。", {"session_id": self.session})
        for wrong in ("那段是我瞎编的。", "是我记错了第三十一回。", "《红楼梦》是你先前提到的。"):
            with self.subTest(wrong=wrong), patch.object(
                self.system.model, "generate", return_value=ModelResponse(wrong, "test", "test", 0),
            ):
                result = manager.handle_input("你怎么接到别的地方了？", conversation_id=self.session)
                self.assertNotEqual(result["reply"], wrong)

    def set_quoted_question(self, sent_at="2026-11-29T21:39:00+08:00"):
        self.target = self.quote(200, time=datetime.fromisoformat(sent_at).timestamp(), message=[
            self.segment("text", text="那我昨天晚上我给你说话没"),
        ])

    def send_here(self):
        with patch("interaction.conversation_manager.now_iso", return_value="2026-11-30T07:51:56+00:00"):
            self.send(self.segment("reply", id=30), self.segment("text", text="这里"))
        return json.loads(self.rows()[-1]["metadata"])["turn_trace"]

    def test_quoted_question_uses_original_date_and_keeps_the_cross_midnight_window(self):
        self.set_quoted_question()
        manager = self.system.conversation
        for stamp, message in (("2026-11-28T10:00:00+00:00", "开始边界"),
                               ("2026-11-28T19:59:59+00:00", "跨午夜记录"),
                               ("2026-11-28T20:00:00+00:00", "截止边界不计入"),
                               ("2026-11-29T11:00:00+00:00", "不能按今天倒推")):
            with patch("interaction.conversation_manager.now_iso", return_value=stamp):
                manager._record("user", message, {"session_id": self.session})
        with patch.object(self.system.model, "generate") as model, patch.object(
            self.system.memory, "search", wraps=self.system.memory.search,
        ) as memory_search:
            trace = self.send_here()
        model.assert_not_called()
        memory_search.assert_not_called()
        self.assertIn("11月28日 18:00 至 11月29日 04:00", self.sent[-1])
        self.assertIn("有你发的 2 条消息", self.sent[-1])
        self.assertEqual(self.rows()[-2]["content"], "这里")
        self.assertTrue(trace["recall_from_quote"] and trace["chat_query_attempted"] and trace["chat_query_succeeded"])
        self.assertEqual(trace["chat_query_result_count"], 2)
        self.assertFalse(trace["model_called"])
        self.assertNotIn("跨午夜记录", json.dumps(trace, ensure_ascii=False))

    def test_only_successful_exact_zero_query_says_no_records(self):
        self.set_quoted_question()
        with patch.object(self.system.model, "generate") as model:
            trace = self.send_here()
            model.assert_not_called()
        self.assertIn("那段时间没有记录", self.sent[-1])
        self.assertTrue(trace["chat_query_succeeded"])
        self.assertEqual(trace["chat_query_result_count"], 0)
        provider = self.system.cognition.language.context_provider
        with patch.object(provider.chat_history, "query", side_effect=RuntimeError("fixture")):
            trace = self.send_here()
        self.assertTrue(trace["chat_query_attempted"])
        self.assertFalse(trace["chat_query_succeeded"])
        self.assertIsNone(trace["chat_query_result_count"])
        self.assertNotIn("没有记录", self.sent[-1])
        self.assertIn("无法核实", self.sent[-1])
        # A success marker from a different range cannot support a zero verdict.
        wrong_range = dict(queried=True, start="2026-11-29T18:00:00+08:00",
                           end_exclusive="2026-11-30T04:00:00+08:00", user_count=0, assistant_count=0)
        with patch.object(provider.chat_history, "query", return_value=wrong_range):
            trace = self.send_here()
        self.assertTrue(trace["chat_query_attempted"])
        self.assertFalse(trace["chat_query_succeeded"])
        self.assertNotIn("没有记录", self.sent[-1])

    def test_unverified_scope_and_missing_quote_time_do_not_query(self):
        self.set_quoted_question()
        self.target.update(target_id=300)
        history = self.system.cognition.language.context_provider.chat_history
        with patch.object(history, "query") as query, patch.object(self.system.model, "generate") as model:
            trace = self.send_here()
            self.assertEqual(self.sent[-1], QUOTE_UNVERIFIED)
            self.assertFalse(trace["recall_from_quote"] or trace["chat_query_attempted"])
            self.target.pop("target_id")
            self.target.pop("time")
            trace = self.send_here()
            query.assert_not_called()
            model.assert_not_called()
        self.assertTrue(trace["recall_from_quote"])
        self.assertFalse(trace["chat_query_attempted"])
        self.assertIn("无法核实它的发送时间", self.sent[-1])

    def test_search_uses_bounded_quote_clue_without_changing_canonical_text(self):
        phrase = "《红楼梦》关于晴雯的片段" * 30
        for sender, limit in ((100, 200), (200, 400)):
            self.target = self.quote(sender, message=[self.segment("text", text=phrase)])
            self.history = [{"message_id": 30}]
            with patch.object(self.system.memory, "search", wraps=self.system.memory.search) as search, patch.object(
                self.system.model, "generate", return_value=ModelResponse("从这里继续。", "test", "test", 0),
            ):
                self.send_here()
                self.assertEqual(search.call_args.args[0], phrase[:limit])
            self.assertEqual(self.rows()[-2]["content"], "这里")
            self.assertFalse(self.harness.db.query("SELECT 1 FROM memories WHERE content LIKE '%关于晴雯%'"))
        with patch.object(self.system.memory, "search", wraps=self.system.memory.search) as search:
            self.send(self.segment("reply", id=30), self.segment("text", text="请换一个话题"))
        self.assertEqual(search.call_args.args[0], "请换一个话题")

    def test_structural_guard_replaces_entire_unsupported_draft_preserving_verified_quote(self):
        self.target = self.quote(100, target_id=200)
        for draft in ("没有依据", "凭空安上去", "随口编的", "没有那条记录，看不到", "这条聊天记录无法检索"):
            with self.subTest(draft=draft), patch.object(self.system.model, "generate", return_value=ModelResponse(
                "请保留这一句。" + draft, "test", "test", 0,
            )) as model:
                trace = self.send_here()
                model.assert_called_once()
            self.assertNotIn(draft, self.sent[-1])
            self.assertNotIn("请保留这一句", self.sent[-1])
            self.assertIn("引用的是我之前说的话", self.sent[-1])
            self.assertIn("「《红楼梦》引用正文」", self.sent[-1])
            self.assertNotIn("> ", self.sent[-1])
            self.assertIn("无法核实", self.sent[-1])
            self.assertFalse(trace["chat_query_attempted"] or trace["chat_query_succeeded"])
            self.assertIs(trace["reply_guard_rewritten"], True)
            self.assertNotIn(draft, json.dumps(trace, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
