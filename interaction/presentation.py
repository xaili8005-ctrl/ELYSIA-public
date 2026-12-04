"""表现层状态桥（手册 10.1 / 10.5）。

职责边界：
- 只把主体已有的状态翻译成界面可呈现的字段，供视觉与语音层使用；
- 不写入人格、情绪或记忆，也不接受前端回传的表现状态；
- 语音服务、立绘素材未就绪时如实标记 unavailable，不伪造能力。

字段说明：
    version      协议版本，前端按版本兼容
    emotion      当前主导情绪（含稳定 key，前端不解析中文）
    expression   当前表达内容（最近一次回复；无则空串）
    action       idle / listening / thinking / speaking
    speech       服务端语音能力：unavailable / ready / speaking
                 （Windows 本地播报由前端自管，不回写这里）
    interaction  idle / chatting
    special      是否展示特殊内容（素材与许可就绪前恒为 False）
"""
from __future__ import annotations

from typing import Any

from interaction.voice import VoiceOutput

PRESENTATION_VERSION = 1

ACTIONS = ("idle", "listening", "thinking", "speaking")

# dominant → 稳定的表现键；新增情绪判定时在此登记对应表现
_EXPRESSION_KEYS = {
    "平静": "calm",
    "愉快/兴奋": "happy",
    "专注": "focused",
    "疲惫": "tired",
    "紧张/压力": "tense",
    "受挫": "frustrated",
    "低落": "low",
}


def expression_key(dominant: str) -> str:
    """把主导情绪转成不含中文的表现键，未知值回退 calm。"""
    return _EXPRESSION_KEYS.get(dominant, "calm")


def emotion_view(emotion: dict[str, Any] | None) -> dict[str, Any]:
    data = emotion or {}
    dominant = str(data.get("dominant") or "平静")
    dimensions = data.get("dimensions")
    return {
        "dominant": dominant,
        "key": expression_key(dominant),
        "dimensions": dimensions if isinstance(dimensions, dict) else {},
    }


def speech_capability() -> str:
    """服务端语音能力：仅当 VoiceOutput 真实可用时才报 ready。"""
    return "ready" if getattr(VoiceOutput, "available", False) else "unavailable"


def build_presentation(
    emotion: dict[str, Any] | None = None,
    *,
    expression: str = "",
    action: str = "idle",
    interaction: str = "idle",
    special: bool = False,
) -> dict[str, Any]:
    if action not in ACTIONS:
        action = "idle"
    return {
        "version": PRESENTATION_VERSION,
        "emotion": emotion_view(emotion),
        "expression": expression,
        "action": action,
        "speech": speech_capability(),
        "interaction": interaction,
        "special": bool(special),
    }
