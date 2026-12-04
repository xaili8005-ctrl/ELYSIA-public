"""情绪八维迁移测试（手册 4.1 → R2 方案 a）。

基础八维（存储）：愉悦度/唤醒度/压力/安全感/亲密倾向/好奇心/挫折感/自主感。
精力/注意力/动机改为派生属性，下游接口不变。
另覆盖旧六维数据兼容加载。
"""
from __future__ import annotations

import unittest

from emotion.emotion_manager import DIMENSIONS, EmotionState
from tests.helpers import SystemHarness


class EmotionEightDimensionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.emotion = self.harness.system.emotion

    def tearDown(self) -> None:
        self.harness.close()

    def test_eight_base_dimensions_stored(self):
        self.assertEqual(len(DIMENSIONS), 8)
        state = self.emotion.current()
        as_dict = state.to_dict()
        self.assertEqual(set(as_dict), set(DIMENSIONS), "存储层只含八维基础维度")
        for dim in ("security", "intimacy", "curiosity", "frustration", "autonomy"):
            self.assertIn(dim, as_dict)
        # 精力/注意力/动机不再独立存储
        for legacy in ("energy", "attention", "motivation"):
            self.assertNotIn(legacy, as_dict)

    def test_derived_states_available_at_baseline(self):
        state = EmotionState.baseline()
        self.assertGreaterEqual(state.energy, 0.5)
        self.assertGreaterEqual(state.attention, 0.5)
        self.assertGreaterEqual(state.motivation, 0.5)

    def test_failure_raises_frustration_and_lowers_motivation(self):
        before = self.emotion.current().motivation
        self.emotion.apply_event("failure", 0.9)
        state = self.emotion.current()
        self.assertGreater(state.frustration, EmotionState.baseline().frustration)
        self.assertLess(state.motivation, before, "挫折感应削弱派生动机")

    def test_fear_lowers_security(self):
        self.emotion.apply_event("fear", 0.9)
        self.assertLess(
            self.emotion.current().security,
            EmotionState.baseline().security,
        )

    def test_novelty_raises_curiosity_and_attention(self):
        attention_before = self.emotion.current().attention
        self.emotion.apply_event("novelty", 0.8)
        state = self.emotion.current()
        self.assertGreater(state.curiosity, EmotionState.baseline().curiosity)
        self.assertGreaterEqual(state.attention, attention_before,
                                "好奇心上升应带动派生注意力")

    def test_high_frustration_dominant_label(self):
        state = EmotionState.baseline()
        for _ in range(4):
            state.apply({"frustration": 0.2})
        self.assertEqual(state.dominant, "受挫")

    def test_legacy_six_dimension_json_loads(self):
        legacy = {"valence": 0.3, "arousal": 0.5, "stress": 0.4,
                  "energy": 0.9, "attention": 0.8, "motivation": 0.7}
        state = EmotionState.from_dict(legacy)
        # 旧三维（energy/attention/motivation）被忽略，由八维重新派生
        self.assertAlmostEqual(state.valence, 0.3)
        self.assertAlmostEqual(state.stress, 0.4)
        self.assertGreaterEqual(state.motivation, 0.5, "派生动机应仍在合理区间")

    def test_persisted_state_roundtrips_eight_dimensions(self):
        self.emotion.apply_event("intimacy", 0.9)
        stored = self.harness.db.query_one(
            "SELECT state_json FROM emotion_states WHERE subject_id = ? "
            "ORDER BY id DESC LIMIT 1", ("elysia",),
        )
        import json
        data = json.loads(stored["state_json"])
        self.assertEqual(set(data), set(DIMENSIONS))


if __name__ == "__main__":
    unittest.main()
