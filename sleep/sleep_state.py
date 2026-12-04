"""SRS 睡眠状态机（说明书 20、21 节）。

PARTIAL_AWARENESS 可以与 DREAM 叠加或交替，不是必须阶段的独立子状态。
SUDDEN_AWAKENING 随后进入 AWAKENING 或 AWAKE。
不强制每次经过所有阶段。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.subject_state import SleepState
from core.utils import now_iso

TRANSITIONS: dict[str, set[str]] = {
    SleepState.AWAKE.value: {
        SleepState.DROWSY.value,
        SleepState.LIGHT_SLEEP.value,
    },
    SleepState.DROWSY.value: {
        SleepState.LIGHT_SLEEP.value,
        SleepState.AWAKE.value,
    },
    SleepState.LIGHT_SLEEP.value: {
        SleepState.DEEP_SLEEP.value,
        SleepState.DREAM.value,
        SleepState.AWAKENING.value,
    },
    SleepState.DEEP_SLEEP.value: {
        SleepState.LIGHT_SLEEP.value,
        SleepState.DREAM.value,
        SleepState.AWAKENING.value,
    },
    SleepState.DREAM.value: {
        SleepState.PARTIAL_AWARENESS.value,
        SleepState.AWAKENING.value,
        SleepState.SUDDEN_AWAKENING.value,
        SleepState.DREAM.value,
        SleepState.LIGHT_SLEEP.value,
    },
    SleepState.PARTIAL_AWARENESS.value: {
        SleepState.DREAM.value,
        SleepState.AWAKENING.value,
        SleepState.SUDDEN_AWAKENING.value,
    },
    SleepState.SUDDEN_AWAKENING.value: {
        SleepState.AWAKENING.value,
        SleepState.AWAKE.value,
    },
    SleepState.AWAKENING.value: {SleepState.AWAKE.value},
}

DREAM_PRIVACY_DESCRIPTIONS = {
    "D0": "梦境存在状态、会话编号等最小元数据",
    "D1": "梦境摘要和分类",
    "D2": "场景、声音、人物和情节",
    "D3": "高度私人、强烈情感或特殊意义的梦境",
}


@dataclass
class SleepStateMachine:
    current: str = SleepState.AWAKE.value
    history: list[dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.history is None:
            self.history = []

    def can_transition(self, target: str) -> bool:
        return target in TRANSITIONS.get(self.current, set())

    def transition(self, target: str, reason: str = "") -> bool:
        if not self.can_transition(target):
            return False
        previous = self.current
        self.current = target
        self.history.append(
            {"from": previous, "to": target, "reason": reason,
             "at": now_iso()}
        )
        if len(self.history) > 200:
            self.history = self.history[-200:]
        return True

    def force(self, target: str, reason: str = "") -> None:
        previous = self.current
        self.current = target
        self.history.append(
            {"from": previous, "to": target, "reason": reason, "at": now_iso()}
        )

    @property
    def sleeping(self) -> bool:
        return self.current not in {
            SleepState.AWAKE.value,
            SleepState.DROWSY.value,
            SleepState.AWAKENING.value,
        }


class SleepTrigger:
    """睡眠触发参考因素；最终决定权属于爱莉希雅。"""

    def evaluate(
        self, *, fatigue: float, attention: float, stress: float,
        memory_pressure: float, resource_pressure: float,
        last_sleep_hours: float,
    ) -> dict[str, Any]:
        score = (
            fatigue * 0.30
            + (1.0 - attention) * 0.20
            + stress * 0.15
            + memory_pressure * 0.15
            + resource_pressure * 0.10
            + min(1.0, last_sleep_hours / 24.0) * 0.10
        )
        return {
            "score": round(score, 3),
            "recommend_sleep": score >= 0.55,
            "factors": {
                "fatigue": fatigue,
                "attention": attention,
                "stress": stress,
                "memory_pressure": memory_pressure,
                "resource_pressure": resource_pressure,
                "last_sleep_hours": last_sleep_hours,
            },
            "note": "触发分数仅作参考，是否入睡由爱莉希雅自主决定。",
        }


class SleepScheduler:
    """睡眠时长与阶段计划；爱莉希雅可动态调整。"""

    def plan(self, minutes: int) -> list[tuple[str, int]]:
        minutes = max(10, minutes)
        light = max(3, int(minutes * 0.25))
        deep = max(5, int(minutes * 0.35))
        dream = max(5, int(minutes * 0.30))
        remaining = max(0, minutes - light - deep - dream)
        return [
            (SleepState.LIGHT_SLEEP.value, light),
            (SleepState.DEEP_SLEEP.value, deep),
            (SleepState.DREAM.value, dream),
            (SleepState.LIGHT_SLEEP.value, remaining),
        ]
