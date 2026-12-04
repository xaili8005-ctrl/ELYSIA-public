"""主动发言的"她自己的话"：措辞交给模型，但闸、审计、降级边界一律不让步。

覆盖：
- 模拟/降级/出错/输出异常 → 回到原意图，绝不把模拟文字当成她说的话
- 沉默：返回 None，审计为 SUPPRESSED，不占每日名额
- 只在权限闸通过之后才调用模型；固定内容的分享（propose_message）不经过语气层
- 提示词含人设、意图、沉默选项、最近说过的话（避免重复）
- 开关关闭时用原意图
- 经心跳落入通知与对话历史
"""
from __future__ import annotations

import io
import json
import threading
import unittest
from unittest.mock import PropertyMock, patch

from core.heartbeat import Heartbeat
from model.model_adapter import DeepSeekAdapter, ModelResponse
from model.model_manager import ModelManager
from tests.helpers import SystemHarness

SEED = "我在安静地运行，也在留意是否有值得继续思考的事情。"


def _response(text: str, *, provider: str = "deepseek", fallback: bool = False) -> ModelResponse:
    return ModelResponse(text=text, provider=provider, model="m", latency_ms=1, fallback=fallback)


class ProactiveVoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system
        self.elysia = self.system.elysia
        self.system.settings.proactive_enabled = True
        proactive = self.system.action.proactive
        proactive.enabled = True
        proactive.window = ""
        proactive.min_interval_seconds = 0
        # 假装接了真实模型（测试基座默认是离线 mock）
        self._real = patch.object(ModelManager, "mock_mode", new_callable=PropertyMock, return_value=False)
        self._real.start()

    def tearDown(self) -> None:
        self._real.stop()
        self.harness.close()

    def _say(self, text: str, **kwargs):
        return patch.object(self.system.model, "generate", return_value=_response(text, **kwargs))

    # ---- 措辞与降级 ----------------------------------------------------

    def test_uses_model_wording(self) -> None:
        with self._say("今天风很轻，我在这儿。"):
            self.assertEqual(self.elysia.proactive_voice("daily", SEED), "今天风很轻，我在这儿。")

    def test_voice_context_explicitly_forbids_web(self) -> None:
        with self._say("今天风很轻。") as generate:
            self.elysia.proactive_voice("daily", SEED)
        self.assertTrue(generate.call_args.kwargs["context"]["no_web"])

    def test_no_web_deepseek_flash_request_has_no_tools_or_thinking(self) -> None:
        adapter = DeepSeekAdapter(
            "test", model="deepseek-flash", web_tools=True, max_retries=0,
        )
        payload = {"choices": [{"message": {"content": "今天风很轻。"}}]}
        with patch.object(
            adapter, "_open", return_value=io.BytesIO(json.dumps(payload).encode()),
        ) as send:
            adapter.generate(
                [{"role": "user", "content": "请说出这一句。"}],
                {"purpose": "proactive_voice", "no_web": True},
            )
        body = json.loads(send.call_args.args[0].data)
        self.assertNotIn("tools", body)
        self.assertNotIn("thinking", body)

    def test_whitespace_is_collapsed(self) -> None:
        with self._say("  今天\n  风很轻  "):
            self.assertEqual(self.elysia.proactive_voice("daily", SEED), "今天 风很轻")

    def test_falls_back_to_seed_when_unsafe_to_use_model_text(self) -> None:
        cases = {
            "mock provider": self._say("我听到你说：……", provider="mock"),
            "degraded": self._say("降级文字", fallback=True),
            "empty": self._say("   "),
            "too long": self._say("长" * 161),
        }
        for name, ctx in cases.items():
            with self.subTest(name), ctx:
                self.assertEqual(self.elysia.proactive_voice("daily", SEED), SEED)

    def test_model_error_falls_back_to_seed(self) -> None:
        with patch.object(self.system.model, "generate", side_effect=RuntimeError("down")):
            self.assertEqual(self.elysia.proactive_voice("daily", SEED), SEED)

    def test_mock_mode_never_calls_model(self) -> None:
        self._real.stop()
        try:
            with patch.object(self.system.model, "generate") as generate:
                self.assertEqual(self.elysia.proactive_voice("daily", SEED), SEED)
            generate.assert_not_called()
        finally:
            self._real.start()

    def test_switch_off_uses_seed(self) -> None:
        self.system.settings.proactive_voice_enabled = False
        with patch.object(self.system.model, "generate") as generate:
            self.assertEqual(self.elysia.proactive_voice("daily", SEED), SEED)
        generate.assert_not_called()

    # ---- 沉默与闸 ------------------------------------------------------

    def test_silence_is_audited_and_does_not_use_quota(self) -> None:
        with self._say("[沉默]"):
            self.assertIsNone(self.system.action.proactive.propose({}, []))
        rows = self.system.action.proactive.recent_actions()
        self.assertEqual([r["status"] for r in rows], ["SUPPRESSED"])
        self.assertIn("沉默", rows[0]["decision"])
        self.assertEqual(rows[0]["message"], SEED)  # 记录的是原本想说的意思
        # 沉默不占名额：随后还能正常说话
        with self._say("我来了。"):
            self.assertEqual(self.system.action.proactive.propose({}, []), "我来了。")

    def test_model_not_called_when_gate_suppresses(self) -> None:
        proactive = self.system.action.proactive
        proactive.min_interval_seconds = 3600
        with self._say("第一句") as generate:
            self.assertEqual(proactive.propose({}, []), "第一句")
            self.assertIsNone(proactive.propose({}, []))  # 最短间隔抑制
        self.assertEqual(generate.call_count, 1)

    def test_concurrent_voice_reservation_holds_daily_quota(self) -> None:
        proactive = self.system.action.proactive
        proactive.daily_max = 1
        entered = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def blocking_voice(kind, seed):
            calls.append(seed)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("测试措辞生成未释放")
            return "第一句"

        proactive.voice = blocking_voice
        outcomes: list[str | None] = []
        worker = threading.Thread(target=lambda: outcomes.append(proactive.propose({}, [])))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            row = self.harness.db.query_one(
                "SELECT status FROM proactive_actions WHERE status = 'PENDING'"
            )
            self.assertIsNotNone(row)
            self.assertIsNone(proactive.propose({}, []))
            self.assertEqual(len(calls), 1)
        finally:
            release.set()
            worker.join(5)

        self.assertEqual(outcomes, ["第一句"])
        statuses = sorted(row["status"] for row in proactive.recent_actions())
        self.assertEqual(statuses, ["EXECUTED", "SUPPRESSED"])

    def test_concurrent_voice_reservation_holds_min_interval(self) -> None:
        proactive = self.system.action.proactive
        proactive.min_interval_seconds = 3600
        entered = threading.Event()
        release = threading.Event()

        def blocking_voice(kind, seed):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("测试措辞生成未释放")
            return "第一句"

        proactive.voice = blocking_voice
        worker = threading.Thread(target=lambda: proactive.propose({}, []))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertIsNone(proactive.propose({}, []))
            suppressed = next(
                row for row in proactive.recent_actions() if row["status"] == "SUPPRESSED"
            )
            self.assertIn("最短间隔", suppressed["decision"])
        finally:
            release.set()
            worker.join(5)

    def test_voice_failure_releases_reservation(self) -> None:
        proactive = self.system.action.proactive
        proactive.daily_max = 1

        def broken_voice(kind, seed):
            raise RuntimeError("generation failed")

        proactive.voice = broken_voice
        self.assertIsNone(proactive.propose({}, []))
        rows = proactive.recent_actions()
        self.assertEqual([row["status"] for row in rows], ["SUPPRESSED"])
        self.assertIn("生成失败", rows[0]["decision"])

        proactive.voice = lambda kind, seed: "恢复后的第一句"
        self.assertEqual(proactive.propose({}, []), "恢复后的第一句")
        self.assertEqual(
            sorted(row["status"] for row in proactive.recent_actions()),
            ["EXECUTED", "SUPPRESSED"],
        )

    def test_fixed_share_bypasses_voice(self) -> None:
        with patch.object(self.system.model, "generate") as generate:
            text = "我查完「光合作用」了，笔记放在待审阅里。"
            self.assertEqual(self.system.action.proactive.propose_message("learning_share", text), text)
        generate.assert_not_called()

    # ---- 提示词 --------------------------------------------------------

    def test_prompt_contains_persona_intent_silence_option_and_recent_speech(self) -> None:
        with self._say("第一句"):
            self.system.action.proactive.propose({}, [])
        messages = self.elysia._proactive_voice_messages("daily", "这次的意图")
        system = messages[0]["content"]
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn(self.system.personality.identity().name, system)
        self.assertIn("这次的意图", system)
        self.assertIn("[沉默]", system)
        self.assertIn("第一句", system)  # 最近说过的话，用于避免重复
        self.assertIn("暂无记录", system)  # 还没有人说过话

    def test_prompt_reports_time_since_user_last_spoke(self) -> None:
        self.system.conversation._record("user", "你好呀", {"session_id": "default"})
        system = self.elysia._proactive_voice_messages("daily", SEED)[0]["content"]
        self.assertIn("不到 1 小时前", system)

    # ---- 端到端 --------------------------------------------------------

    def test_voice_reaches_notification_and_history_through_heartbeat(self) -> None:
        clock = [1000.0]
        beat = Heartbeat(self.system, decay_interval=0, proactive_interval=10, monotonic=lambda: clock[0])
        clock[0] += 10
        with self._say("今天想先陪你安静一会儿。"):
            done = beat.tick()
        self.assertEqual(done["delivered"][0]["content"], "今天想先陪你安静一会儿。")
        history = self.system.conversation.display_history("default", 5)
        self.assertEqual(history[-1]["text"], "今天想先陪你安静一会儿。")


if __name__ == "__main__":
    unittest.main()
