"""情绪识别词表覆盖回归测试（修复：愤怒/难过/害怕 等强情绪词此前漏识别）。"""
from __future__ import annotations

import unittest

from emotion.emotion_manager import EmotionManager
from tests.helpers import SystemHarness


class InferEventTests(unittest.TestCase):
    def test_strong_anger_detected(self) -> None:
        event, intensity = EmotionManager.infer_event("我非常非常愤怒！！！")
        self.assertEqual(event, "conflict")
        self.assertGreaterEqual(intensity, 0.9)

    def test_fear_detected(self) -> None:
        event, intensity = EmotionManager.infer_event("我有点害怕，怕死了")
        self.assertEqual(event, "fear")
        self.assertGreaterEqual(intensity, 0.8)

    def test_sadness_detected(self) -> None:
        event, intensity = EmotionManager.infer_event("今天很难过，非常悲伤")
        self.assertEqual(event, "sadness")
        self.assertGreaterEqual(intensity, 0.8)

    def test_neutral_still_neutral(self) -> None:
        event, _ = EmotionManager.infer_event("帮我看看今天的天气怎么样")
        self.assertEqual(event, "neutral")

    def test_strong_anger_beats_weak_conflict_words(self) -> None:
        # 「愤怒」优先于弱冲突词：强度取 0.9 而非 0.6
        _, intensity = EmotionManager.infer_event("我愤怒到了极点，实在失望")
        self.assertGreaterEqual(intensity, 0.9)

    def test_everyday_colloquial_and_tone_cues(self) -> None:
        self.assertEqual(EmotionManager.infer_event("哈哈哈太好了")[0], "praise")
        self.assertEqual(EmotionManager.infer_event("今天好委屈，有点想哭")[0], "sadness")
        self.assertEqual(EmotionManager.infer_event("终于搞定了")[0], "success")
        self.assertEqual(EmotionManager.infer_event("早安，想你啦")[0], "intimacy")
        self.assertEqual(EmotionManager.infer_event("总算松了口气，好舒服")[0], "rest")
        self.assertEqual(EmotionManager.infer_event("哇，居然还能这样")[0], "novelty")
        self.assertEqual(EmotionManager.infer_event("昨晚熬夜了，好疲惫")[0], "fatigue")
        _, base_intensity = EmotionManager.infer_event("太好了")
        _, boosted_intensity = EmotionManager.infer_event("太好了！！")
        self.assertGreater(boosted_intensity, base_intensity)


class EmotionApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = SystemHarness()
        self.emotion = self.harness.system.emotion

    def tearDown(self) -> None:
        self.harness.close()

    def test_anger_text_actually_changes_state(self) -> None:
        before = self.emotion.current().to_dict()
        self.emotion.apply_from_text("我非常非常愤怒！！！")
        after = self.emotion.current().to_dict()
        # 修复前：事件误判 neutral、deltas 为空、状态纹丝不动
        self.assertLess(after["valence"], before["valence"], "愤怒应降低效价")
        self.assertGreater(after["stress"], before["stress"], "愤怒应升高压力")

    def test_sadness_text_changes_state(self) -> None:
        before = self.emotion.current().to_dict()
        self.emotion.apply_from_text("今天太难过了")
        after = self.emotion.current().to_dict()
        self.assertLess(after["valence"], before["valence"])


class DominantLabelTests(unittest.TestCase):
    """dominant 标签阈值回归（修复：愤怒后仍标「愉快/兴奋」）。"""

    def _make_state(self, **kwargs) -> "EmotionState":
        from emotion.emotion_manager import EmotionState

        return EmotionState(**kwargs)

    def test_high_stress_with_positive_valence_is_tense(self) -> None:
        state = self._make_state(valence=0.45, arousal=0.6, stress=0.65)
        self.assertEqual(state.dominant, "紧张/压力")

    def test_happy_state_still_labeled_happy(self) -> None:
        state = self._make_state(valence=0.85, arousal=0.7, stress=0.2)
        self.assertEqual(state.dominant, "愉快/兴奋")

    def test_mildly_positive_valence_not_labeled_excited(self) -> None:
        state = self._make_state(valence=0.50, arousal=0.6, stress=0.3)
        self.assertNotEqual(state.dominant, "愉快/兴奋")


if __name__ == "__main__":
    unittest.main()
