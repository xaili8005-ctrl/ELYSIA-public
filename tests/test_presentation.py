"""表现层状态桥测试（手册 10.1 / 10.5）。

覆盖：情绪→表现键映射、动作白名单回落、语音能力如实上报。
表现层只做翻译，不写回主体。
"""
from __future__ import annotations

import unittest

from interaction.presentation import (
    PRESENTATION_VERSION,
    build_presentation,
    expression_key,
    speech_capability,
)


class ExpressionKeyTests(unittest.TestCase):
    def test_known_dominant_maps_to_stable_key(self) -> None:
        self.assertEqual(expression_key("愉快/兴奋"), "happy")
        self.assertEqual(expression_key("紧张/压力"), "tense")
        self.assertEqual(expression_key("低落"), "low")

    def test_unknown_dominant_falls_back_to_calm(self) -> None:
        self.assertEqual(expression_key("未知情绪"), "calm")


class BuildPresentationTests(unittest.TestCase):
    def test_defaults_are_idle_and_honest(self) -> None:
        data = build_presentation({"dominant": "平静", "dimensions": {"valence": 0.1}})
        self.assertEqual(data["version"], PRESENTATION_VERSION)
        self.assertEqual(data["action"], "idle")
        self.assertEqual(data["interaction"], "idle")
        self.assertEqual(data["emotion"]["key"], "calm")
        self.assertEqual(data["emotion"]["dimensions"], {"valence": 0.1})
        self.assertFalse(data["special"])

    def test_speech_capability_is_reported_truthfully(self) -> None:
        # 服务端未接入 TTS 时必须报 unavailable，不能声称能说话
        self.assertEqual(build_presentation()["speech"], speech_capability())
        self.assertIn(build_presentation()["speech"], ("unavailable", "ready"))

    def test_unknown_action_falls_back_to_idle(self) -> None:
        self.assertEqual(build_presentation(action="dance")["action"], "idle")

    def test_missing_emotion_is_tolerated(self) -> None:
        data = build_presentation(None, expression="你好", action="speaking")
        self.assertEqual(data["emotion"]["dominant"], "平静")
        self.assertEqual(data["emotion"]["key"], "calm")
        self.assertEqual(data["expression"], "你好")
        self.assertEqual(data["action"], "speaking")


if __name__ == "__main__":
    unittest.main()
