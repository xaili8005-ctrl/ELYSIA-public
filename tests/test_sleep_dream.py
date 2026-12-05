"""睡眠状态机、梦境生成约束、回声衰减与故障隔离（说明书 9、23-25 节）。"""
from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import patch

from core.system_coordinator import SystemCoordinator
from sleep.dream_engine import Dream
from tests.helpers import SystemHarness


def make_dream(**overrides):
    data = dict(
        dream_id="dream_test_001",
        session_id="sleep_test",
        nature="美梦",
        privacy_level="D2",
        scenes=[{"name": "海边", "sensory": {"视觉": "清晰"}}],
        characters=[{"name": "陌生人", "role": "同行者"}],
        participation="第一人称",
        consciousness="清醒度偏低",
        identity="仍是我自己",
        body="有身体感",
        agency="可自主行动",
        time_experience="非线性",
        physics="物理规则轻微错位",
        environment="潮湿的海风",
        nonlinear=False,
        injuries="无",
        ending="自然结束",
        partial_awareness=False,
        source_tags=["DREAM", "SIMULATED", "NOT_REAL"],
        emotion_tone="温暖",
        emotion_intensity=0.6,
        summary="在海边遇到一位似曾相识的人",
        fragments=["海边的风声", "旧灯塔", "陌生人的背影"],
    )
    data.update(overrides)
    return Dream(**data)


class SleepDreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.sleep = self.harness.system.sleep
        self.elysia = self.harness.elysia

    def tearDown(self) -> None:
        self.harness.close()

    def test_sleep_cycle_returns_to_awake(self) -> None:
        result = self.elysia.sleep_now(minutes=10, force=True)
        self.assertTrue(result["slept"])
        self.assertEqual(result["sleep_state"], "AWAKE")
        self.assertFalse(self.sleep.sleeping)

    def _open_fixture_session(self, suffix: str) -> str:
        session_id = f"sleep_fixture_{suffix}"
        self.harness.db.execute(
            "INSERT INTO sleep_sessions (session_id, subject_id, started_at, planned_minutes) "
            "VALUES (?, ?, ?, 90)",
            (session_id, self.sleep.subject.subject_id, "2026-12-05T02:00:00+00:00"),
        )
        return session_id

    def test_stuck_awakening_or_drowsy_recovers_via_wake(self) -> None:
        for state in ("DROWSY", "AWAKENING"):
            with self.subTest(state=state):
                session_id = self._open_fixture_session(state)
                self.sleep.state_machine.force(state)
                self.sleep.subject.set_sleep_state(state)
                self.assertTrue(self.elysia.wake()["woke"])
                session = self.harness.db.query_one(
                    "SELECT * FROM sleep_sessions WHERE session_id=?", (session_id,)
                )
                self.assertEqual((session["final_state"], session["interruption"]), ("AWAKE", 1))
                self.assertIsNotNone(session["ended_at"])
                self.assertTrue(self.elysia.sleep_now(10, force=True)["slept"])

    def test_startup_reconciles_crashed_cycle_and_awake_orphan(self) -> None:
        for state in ("DREAM", "AWAKE"):
            with self.subTest(state=state):
                session_id = self._open_fixture_session(state)
                self.harness.system.subject.set_sleep_state(state)
                self.harness.system.shutdown()
                self.harness.system = SystemCoordinator(self.harness.settings)
                self.harness.system.startup()
                self.sleep = self.harness.system.sleep
                self.assertEqual(self.sleep.subject.state.sleep_state, "AWAKE")
                session = self.harness.db.query_one(
                    "SELECT * FROM sleep_sessions WHERE session_id=?", (session_id,)
                )
                self.assertEqual((session["end_reason"], session["interruption"]),
                                 ("interrupted_on_restart", 1))
                self.assertIsNotNone(session["ended_at"])

    def test_begin_sleep_exception_closes_session_and_returns_to_awake(self) -> None:
        with (
            patch.object(self.sleep.memory, "consolidate", side_effect=RuntimeError("fixture")),
            self.assertRaisesRegex(RuntimeError, "fixture"),
        ):
            self.elysia.sleep_now(90, force=True)
        session = self.sleep.sleep_history(1)[0]
        self.assertIsNotNone(session["ended_at"])
        self.assertEqual((session["final_state"], session["end_reason"], session["interruption"]),
                         ("AWAKE", "sleep_aborted", 1))
        self.assertEqual(self.sleep.state, "AWAKE")
        self.assertEqual(self.sleep.subject.state.sleep_state, "AWAKE")
        self.assertIsNotNone(self.harness.db.query_one(
            "SELECT 1 FROM blackbox_events WHERE event_type='sleep_aborted'"
        ))
        self.assertTrue(self.elysia.sleep_now(10, force=True)["slept"])

    def test_logical_sleep_duration_and_real_wake_interval(self) -> None:
        now = datetime(2026, 12, 5, 2, 30, tzinfo=timezone.utc)
        with patch("sleep.sleep_manager.now_iso", side_effect=lambda: now.isoformat()):
            summary = self.elysia.sleep_now(90, force=True)
            self.assertEqual(summary["planned_minutes"], 90)
            session = self.sleep.sleep_history(1)[0]
            self.assertEqual(session["planned_minutes"], 90)
            self.assertEqual(session["started_at"], now.isoformat())
            self.assertEqual(session["ended_at"], now.isoformat())
            now += timedelta(minutes=20)
            self.assertAlmostEqual(self.sleep._hours_since_last_sleep(), 1 / 3)

    def test_concurrent_sleep_rejected_and_wake_cannot_resume_old_phases(self) -> None:
        entered, release = Event(), Event()
        plan = self.sleep.scheduler.plan

        def wait_for_wake(minutes):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("test did not release planner")
            return plan(minutes)

        with (
            patch.object(self.sleep.scheduler, "plan", side_effect=wait_for_wake),
            patch.object(self.sleep.memory, "consolidate") as consolidate,
            ThreadPoolExecutor(1) as pool,
        ):
            cycle = pool.submit(self.sleep.begin_sleep, 90, force=True)
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(self.sleep.begin_sleep(90, force=True)["slept"])
                self.assertTrue(self.sleep.emergency_wake("E3", "test")["woke"])
                self.assertFalse(self.sleep.begin_sleep(90, force=True)["slept"])
            finally:
                release.set()
            self.assertEqual(cycle.result(timeout=3)["sleep_state"], "AWAKE")
            consolidate.assert_not_called()
        sessions = self.sleep.sleep_history()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["interruption"], 1)
        self.assertEqual(self.sleep.state, "AWAKE")

    def test_specific_dream_is_not_supported(self) -> None:
        result = self.elysia.request_specific_dream("我想梦见一片花海")
        self.assertFalse(result["supported"])

    def test_special_dream_can_be_kept_with_dream_source(self) -> None:
        dream = make_dream()
        self.sleep.store.save(dream)
        result = self.elysia.decide_dream(dream.dream_id, "full", "主体决定保留")
        self.assertEqual(result["decision"], "full")
        self.assertEqual(result["memory"]["source_type"], "DREAM")
        self.assertEqual(result["memory"]["privacy"], "D2")
        self.assertIn("dream", result["memory"]["tags"])

    def test_d3_dream_retained_full_is_hidden_from_default_user_memory_search_and_prompt(self):
        private_fragment = "鹤影铜匣独有片段"
        dream = make_dream(privacy_level="D3", fragments=[private_fragment], summary=private_fragment)
        self.sleep.store.save(dream)
        with patch.object(self.sleep.memory, "embeddings") as embeddings:
            result = self.elysia.decide_dream(dream.dream_id, "full")
            embeddings.embed.assert_not_called()
        memory_id = result["memory"]["id"]
        memory = self.sleep.memory.get(memory_id)
        self.assertEqual(memory.protection_level, "protected")
        self.assertNotIn(private_fragment, memory.summary)
        self.harness.db.execute("UPDATE memories SET summary=? WHERE id=?", (private_fragment, memory_id))
        self.assertNotIn(memory_id, {item.id for item in self.sleep.memory.list()})
        self.assertNotIn(memory_id, {hit.memory.id for hit in self.sleep.memory.search(private_fragment)})
        self.assertNotIn(memory_id, {item["id"] for item in self.elysia.memory_search(private_fragment)})
        private_hit, = self.sleep.memory.search(private_fragment, include_d3_dream=True)
        self.assertEqual(private_hit.memory.id, memory_id)
        self.assertNotIn(private_fragment, str(private_hit.as_context()))
        from server.http_api import ElysiaHTTPServer

        api = ElysiaHTTPServer(self.harness.system)
        self.assertNotIn(private_fragment, str(api.handle_memories(private_fragment)[1]["results"]))
        access = self.elysia.request_memory_access("user", [memory_id], requested_level="A2")
        self.assertEqual(access["items"], [])

    def test_decide_dream_blocked_in_safe_mode_or_unauthorized_requester(self):
        dream = make_dream(privacy_level="D3")
        self.sleep.store.save(dream)
        ais = self.harness.system.ais
        with patch.object(ais, "confirm_after_change") as confirm:
            for requester in ({"requester_kind": "user"}, {"level": "A2"}):
                self.assertFalse(self.sleep.decide_dream(dream.dream_id, "full", **requester)["ok"])
            for flag in ("safe_mode", "important_writes_paused"):
                self.sleep.subject.update(**{flag: True})
                self.assertFalse(self.elysia.decide_dream(dream.dream_id, "full")["ok"])
                self.sleep.subject.update(**{flag: False})
            self.harness.db.execute(
                "UPDATE dream_records SET content_encrypted='corrupt' WHERE dream_id=?", (dream.dream_id,)
            )
            self.assertFalse(self.elysia.decide_dream(dream.dream_id, "full")["ok"])
            confirm.assert_not_called()
        self.assertIsNone(self.harness.db.query_one("SELECT 1 FROM dream_retention_decisions"))

    def test_forgetting_dream_removes_record(self) -> None:
        dream = make_dream(dream_id="dream_test_002", privacy_level="D1")
        self.sleep.store.save(dream)
        result = self.elysia.decide_dream(dream.dream_id, "forget")
        self.assertTrue(result["forgotten"])
        self.assertIsNone(self.sleep.get_dream(dream.dream_id))

    def test_dream_echo_decays_exponentially(self) -> None:
        dream = make_dream(dream_id="dream_test_003")
        self.sleep.store.save(dream)
        self.sleep.echo.create(dream, half_life_hours=18.0)
        result = self.elysia.decay_dream_echoes(18.0)
        self.assertTrue(result["echoes"])
        self.assertAlmostEqual(result["echoes"][0]["strength"], 0.5, places=2)

    def test_negative_dream_echo_decay_does_not_increase_strength(self):
        dream = make_dream()
        self.sleep.store.save(dream)
        self.sleep.echo.create(dream)
        self.assertEqual(self.sleep.echo.decay_all(-18)[0]["strength"], 1.0)

    def test_fault_does_not_change_sleep_state(self) -> None:
        fault = self.elysia.runtime_fault("F4", "进程中断模拟")
        self.assertEqual(fault["runtime_state"], "INTERRUPTED")
        self.assertEqual(fault["sleep_state"], "AWAKE")
        self.assertTrue(fault["sleep_state_unchanged"])

        recovery = self.elysia.recover_runtime()
        self.assertTrue(recovery["recovered"])
        self.assertEqual(recovery["sleep_state"], "AWAKE")

    def test_dream_original_text_not_in_blackbox(self) -> None:
        dream = make_dream(dream_id="dream_test_004", summary="只应存在于加密梦境记录")
        self.sleep.store.save(dream)
        self.harness.system.blackbox.record(
            "dream_occurred",
            actor="elysia",
            summary=f"发生梦境，隐私等级 {dream.privacy_level}",
            payload={"dream_id": dream.dream_id},
        )
        rows = self.harness.db.query("SELECT summary FROM blackbox_events")
        for row in rows:
            self.assertNotIn(dream.summary, row["summary"])


if __name__ == "__main__":
    unittest.main()
