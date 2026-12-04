"""睡眠状态机、梦境生成约束、回声衰减与故障隔离（说明书 9、23-25 节）。"""
from __future__ import annotations

import unittest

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
