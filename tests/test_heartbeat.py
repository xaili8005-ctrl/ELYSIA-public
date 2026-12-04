"""心跳验收：把衰减、主动交流、通知投递按节拍接起来，并保证边界不被突破。

覆盖：
- 睡眠 / 重要写入暂停期间整拍跳过
- 衰减按间隔执行并发事件；默认关闭
- 主动交流：需 enabled + interval；权限闸仍然生效（被抑制也留审计）；发言落入对话历史
- 非主动通知被排空为 notification 事件，不进对话历史
- 单个任务出错被隔离，只记录不抛出
- 线程能启动/停止
- WebSocket：在线前端能收到主动推送
"""
from __future__ import annotations

import json
import threading
import time
import unittest
from unittest.mock import PropertyMock, patch

from core.heartbeat import Heartbeat
from sleep.sleep_manager import SleepManager
from tests.helpers import SystemHarness
from tests.test_ws_server import ServerTestBase
from server.http_api import ws_read_frame


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _topics(system) -> list[str]:
    return [item["topic"] for item in system.event_bus.history(200)]


class HeartbeatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.system = self.harness.system
        self.clock = _Clock()

    def tearDown(self) -> None:
        self.harness.close()

    def _beat(self, **kwargs) -> Heartbeat:
        kwargs.setdefault("decay_interval", 0)
        kwargs.setdefault("proactive_interval", 0)
        return Heartbeat(self.system, monotonic=self.clock, **kwargs)

    def _allow_proactive(self, *, min_interval: int = 0) -> None:
        self.system.settings.proactive_enabled = True
        proactive = self.system.action.proactive
        proactive.enabled = True
        proactive.window = ""  # 非法/空窗口视为不限制，避免测试依赖当前时刻
        proactive.min_interval_seconds = min_interval

    # ---- 边界 ----------------------------------------------------------

    def test_skips_whole_tick_while_sleeping(self) -> None:
        beat = self._beat(decay_interval=10)
        self.clock.now += 100
        with patch.object(SleepManager, "sleeping", new_callable=PropertyMock, return_value=True):
            self.assertEqual(beat.tick(), {"skipped": "sleeping"})
        self.assertNotIn("memory.decay", _topics(self.system))

    def test_skips_when_important_writes_paused(self) -> None:
        beat = self._beat(decay_interval=10)
        self.system.subject.update(important_writes_paused=True)
        self.clock.now += 100
        self.assertEqual(beat.tick(), {"skipped": "writes_paused"})

    def test_retries_persisted_message_after_wake_callback_failure(self) -> None:
        self.system.sleep.state_machine.force("LIGHT_SLEEP")
        result = self.system.conversation.handle_input("排队的消息", client_message_id="queued-test")
        self.assertTrue(result["queued"])
        with patch.object(self.system.sleep, "on_resume", side_effect=RuntimeError("temporary")):
            self.assertEqual(self.system.elysia.wake()["resumed_messages"], 0)
        beat = self._beat()
        self.assertEqual(beat.tick()["resumed_messages"], 1)
        self.assertNotIn("resumed_messages", beat.tick())
        history = self.system.conversation.display_history("default", 20, "queued-test")
        self.assertEqual([entry["role"] for entry in history], ["user", "assistant"])

    # ---- 衰减 ----------------------------------------------------------

    def test_decay_runs_when_due_and_publishes_event(self) -> None:
        self.harness.write_memory("我喜欢在雨天听古典音乐")
        beat = self._beat(decay_interval=100)
        self.clock.now += 50
        self.assertNotIn("decay", beat.tick())
        self.clock.now += 50
        done = beat.tick()
        self.assertIn("transitions", done["decay"])
        self.assertIn("memory.decay", _topics(self.system))
        # 间隔重新计时：紧接着的下一拍不再衰减
        self.clock.now += 1
        self.assertNotIn("decay", beat.tick())

    def test_decay_is_off_by_default(self) -> None:
        beat = Heartbeat(self.system, monotonic=self.clock)
        self.assertEqual(beat.decay_interval, 0)
        self.clock.now += 10**6
        self.assertNotIn("decay", beat.tick())

    # ---- 主动交流 ------------------------------------------------------

    def test_proactive_speaks_and_is_recorded_in_history(self) -> None:
        self._allow_proactive()
        beat = self._beat(proactive_interval=10)
        self.clock.now += 10
        done = beat.tick()
        self.assertTrue(done["proactive"])
        self.assertEqual(len(done["delivered"]), 1)
        item = done["delivered"][0]
        self.assertEqual(item["priority"], "proactive")
        self.assertIn("proactive.message", _topics(self.system))
        history = self.system.conversation.display_history("default", 10)
        self.assertEqual(history[-1]["role"], "assistant")
        self.assertEqual(history[-1]["text"], item["content"])
        self.assertEqual(history[-1]["id"], item["message_id"])
        self.assertEqual(self.system.conversation.notifications.pending, [])

    def test_proactive_gate_still_suppresses_and_audits(self) -> None:
        self._allow_proactive(min_interval=3600)
        beat = self._beat(proactive_interval=10)
        self.clock.now += 10
        self.assertTrue(beat.tick()["proactive"])
        self.clock.now += 10
        done = beat.tick()
        self.assertIsNone(done["proactive"])
        self.assertNotIn("delivered", done)
        statuses = [row["status"] for row in self.system.action.proactive.recent_actions()]
        self.assertEqual(sorted(statuses), ["EXECUTED", "SUPPRESSED"])

    def test_proactive_needs_both_switch_and_interval(self) -> None:
        self._allow_proactive()
        self.clock.now += 10**6
        self.assertNotIn("proactive", self._beat(proactive_interval=0).tick())
        self.system.settings.proactive_enabled = False
        self.assertNotIn("proactive", self._beat(proactive_interval=10).tick())

    def test_settings_switch_reaches_proactive_action(self) -> None:
        # 回归：配置里的 proactive_enabled 以前没有接到 ProactiveAction.enabled
        from core.system_coordinator import SystemCoordinator
        from tests.helpers import make_settings
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            settings = make_settings(Path(tmp))
            settings.ensure_dirs()
            settings.proactive_enabled = True
            system = SystemCoordinator(settings)
            try:
                self.assertTrue(system.action.proactive.enabled)
            finally:
                system.shutdown()

    # ---- 自主研究 ------------------------------------------------------

    def _research_result(self, **extra) -> dict:
        return {"decision": "ADOPTED", "topic": "光合作用", "session_id": "s1", **extra}

    def test_research_is_off_by_default(self) -> None:
        beat = Heartbeat(self.system, monotonic=self.clock)
        self.assertEqual(beat.research_interval, 0)
        self.clock.now += 10**6
        with patch.object(self.system.elysia, "research_cycle") as cycle:
            self.assertNotIn("research", beat.tick())
        cycle.assert_not_called()

    def test_research_saved_note_is_shared_without_repeating_web_content(self) -> None:
        self._allow_proactive()
        beat = self._beat(research_interval=60)
        self.clock.now += 60
        result = self._research_result(saved=True, note="网页里的长篇内容", sources=[{"url": "https://x.y"}])
        with patch.object(self.system.elysia, "research_cycle", return_value=result):
            done = beat.tick()
        self.assertEqual(done["research"]["topic"], "光合作用")
        self.assertNotIn("note", done["research"])
        self.assertIn("learning.researched", _topics(self.system))
        shared = done["delivered"][0]
        self.assertEqual(shared["priority"], "proactive")
        self.assertIn("光合作用", shared["content"])
        self.assertIn("待审阅", shared["content"])
        self.assertNotIn("网页里的长篇内容", shared["content"])
        audit = self.system.action.proactive.recent_actions()
        self.assertEqual(audit[0]["kind"], "learning_share")

    def test_research_not_saved_or_paused_shares_nothing(self) -> None:
        self._allow_proactive()
        beat = self._beat(research_interval=60)
        for result in (
            self._research_result(saved=False, reason="联网失败"),
            {"decision": "PAUSED", "reason": "睡眠、安全或审计状态暂不允许联网研究"},
            {"decision": "BUDGET_EXHAUSTED", "topic": "x"},
        ):
            self.clock.now += 60
            with patch.object(self.system.elysia, "research_cycle", return_value=result):
                done = beat.tick()
            self.assertNotIn("delivered", done)
        self.assertEqual(self.system.action.proactive.recent_actions(), [])

    def test_research_share_goes_through_the_same_gate(self) -> None:
        self._allow_proactive(min_interval=3600)
        beat = self._beat(research_interval=60)
        with patch.object(self.system.elysia, "research_cycle",
                          return_value=self._research_result(saved=True)):
            self.clock.now += 60
            self.assertEqual(len(beat.tick()["delivered"]), 1)
            self.clock.now += 60
            self.assertNotIn("delivered", beat.tick())  # 最短间隔抑制，但留审计
        statuses = sorted(r["status"] for r in self.system.action.proactive.recent_actions())
        self.assertEqual(statuses, ["EXECUTED", "SUPPRESSED"])

    def test_research_share_respects_master_switch(self) -> None:
        self._allow_proactive()
        self.system.settings.proactive_enabled = False
        beat = self._beat(research_interval=60)
        self.clock.now += 60
        with patch.object(self.system.elysia, "research_cycle",
                          return_value=self._research_result(saved=True)):
            self.assertNotIn("delivered", beat.tick())

    # ---- 通知与容错 ----------------------------------------------------

    def test_non_proactive_notifications_are_drained_as_events_only(self) -> None:
        self.system.conversation.notifications.push("消息已进入待处理队列。", "E1")
        beat = self._beat()
        done = beat.tick()
        self.assertEqual(done["delivered"][0]["priority"], "E1")
        self.assertIn("notification", _topics(self.system))
        self.assertNotIn("proactive.message", _topics(self.system))
        self.assertEqual(self.system.conversation.display_history("default", 10), [])
        self.assertEqual(self.system.conversation.notifications.pending, [])

    def test_delivery_failure_requeues_only_failed_notification(self) -> None:
        bad = self.system.conversation.notifications.push("坏通知", "E1")
        good = self.system.conversation.notifications.push("好通知", "E1")
        beat = self._beat()
        original_publish = self.system.event_bus.publish

        def flaky_publish(topic, payload):
            if topic == "notification" and payload.get("id") == bad.notification_id:
                raise RuntimeError("send failed")
            return original_publish(topic, payload)

        with patch.object(self.system.event_bus, "publish", side_effect=flaky_publish):
            delivered = beat._deliver()

        self.assertEqual([item["id"] for item in delivered], [good.notification_id])
        self.assertEqual(
            [item.notification_id for item in self.system.conversation.notifications.pending],
            [bad.notification_id],
        )
        retried = beat._deliver()
        self.assertEqual([item["id"] for item in retried], [bad.notification_id])
        self.assertEqual(self.system.conversation.notifications.pending, [])

    def test_job_failure_is_contained(self) -> None:
        beat = self._beat(decay_interval=10)
        self.clock.now += 10
        with patch.object(self.system.memory, "decay_tick", side_effect=RuntimeError("boom")):
            done = beat.tick()  # 不抛出
        self.assertEqual(done["decay"], {"error": "boom"})
        self.assertIn("heartbeat.error", _topics(self.system))
        self.assertIn("boom", beat.last_error)

    def test_event_handler_error_is_logged_not_raised(self) -> None:
        def bad(_event) -> None:
            raise ValueError("handler broke")

        self.system.event_bus.subscribe("x.test", bad)
        with self.assertLogs("elysia.event_bus", level="ERROR"):
            self.system.event_bus.publish("x.test", {})

    # ---- 线程 ----------------------------------------------------------

    def test_concurrent_ticks_are_single_flight(self) -> None:
        beat = self._beat(decay_interval=10)
        self.clock.now += 10
        entered = threading.Event()
        release = threading.Event()

        def blocking_decay():
            entered.set()
            if not release.wait(5):
                raise RuntimeError("测试衰减未释放")
            return {"transitions": 0}

        with patch.object(self.system.memory, "decay_tick", side_effect=blocking_decay) as decay:
            worker = threading.Thread(target=beat.tick)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(beat.tick(), {"skipped": "tick_in_progress"})
            finally:
                release.set()
                worker.join(5)

        decay.assert_called_once()
        self.assertEqual(beat.ticks, 1)

    def test_start_is_idempotent_and_stop_blocks_later_ticks(self) -> None:
        beat = Heartbeat(
            self.system, tick_seconds=60, decay_interval=10,
            proactive_interval=0, monotonic=self.clock,
        )
        beat.start()
        first_thread = beat._thread
        beat.start()
        self.assertIs(beat._thread, first_thread)
        beat.stop()
        self.assertFalse(beat.running)

        self.clock.now += 100
        with patch.object(self.system.memory, "decay_tick") as decay, patch.object(
            self.system.conversation.notifications, "drain"
        ) as drain:
            self.assertEqual(beat.tick(), {"skipped": "stopped"})
        decay.assert_not_called()
        drain.assert_not_called()

    def test_thread_ticks_and_stops(self) -> None:
        beat = Heartbeat(self.system, tick_seconds=1, decay_interval=0, proactive_interval=0)
        beat.start()
        try:
            deadline = time.time() + 5
            while beat.ticks < 1 and time.time() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(beat.ticks, 1)
            self.assertTrue(beat.running)
        finally:
            beat.stop()
        self.assertFalse(beat.running)


class HeartbeatPushTests(ServerTestBase):
    def test_online_client_receives_proactive_push(self) -> None:
        sock, stream = self.ws_handshake()
        deadline = time.time() + 3
        while not self.server._ws_connections and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.server._ws_connections), 1)

        self.harness.system.conversation.notifications.push("今天想和你说说话。", "proactive")
        if self.server.heartbeat is None:
            self.server.heartbeat = Heartbeat(
                self.harness.system, decay_interval=0, proactive_interval=0,
            )
        self.server.heartbeat.tick()

        fin, opcode, payload = ws_read_frame(stream)
        data = json.loads(payload)
        self.assertEqual(data["type"], "proactive")
        self.assertEqual(data["reply"], "今天想和你说说话。")
        self.assertFalse(data["queued"])
        self.assertIn("presentation", data)
        history = self.harness.system.conversation.display_history("default", 10)
        self.assertEqual(history[-1]["id"], data["reply_id"])


if __name__ == "__main__":
    unittest.main()
