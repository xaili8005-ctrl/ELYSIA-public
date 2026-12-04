"""语音输入/输出占位层（说明书 13、38 节）。

当前实现不接入真实语音服务；接口保留，降级为文字，避免伪装能力。
"""
from __future__ import annotations

from typing import Any


class VoiceInput:
    available = False

    def transcribe(self, audio: Any = None) -> dict[str, Any]:
        return {
            "available": False,
            "text": "",
            "note": "未配置语音识别服务，已降级为文字输入。",
        }


class VoiceOutput:
    available = False

    def speak(self, text: str) -> dict[str, Any]:
        return {
            "available": False,
            "spoken": False,
            "text": text,
            "note": "未配置语音合成服务，已降级为文字输出。",
        }
