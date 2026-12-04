"""MFRS 记忆保持与检索机制（说明书 8.3、8.4 节）。

时间保持强度：F(t) = exp(-ln(2) * t / H)
动态半衰期：H = H0 * M
保留价值：R = 0.30I + 0.20C + 0.20S + 0.15P + 0.15E
调用价值：A = 0.30Q + 0.25F + 0.20U + 0.15I + 0.10C

变量命名与说明书一致：retention_strength / stability_multiplier /
retention_score / retrieval_score。
"""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

from core.utils import clamp, parse_iso, now_iso
from memory.memory_types import Lifecycle, Memory

DEFAULT_REVIEW_DAYS = (1, 3, 7, 15, 30)
LIFECYCLE_ORDER = [
    Lifecycle.ACTIVE.value,
    Lifecycle.STABLE.value,
    Lifecycle.DORMANT.value,
    Lifecycle.ARCHIVED.value,
    Lifecycle.DELETED.value,
]


class RetentionEngine:
    def __init__(self, half_life_days: float = 30.0, stability_min: float = 0.5,
                 stability_max: float = 4.0) -> None:
        self.half_life_days = max(1.0, half_life_days)
        self.stability_min = stability_min
        self.stability_max = stability_max

    def dynamic_half_life(self, stability_multiplier: float) -> float:
        m = clamp(stability_multiplier, self.stability_min, self.stability_max)
        return self.half_life_days * m

    def retention_strength(self, age_days: float, half_life_days: float) -> float:
        if half_life_days <= 0:
            return 0.0
        return clamp(math.exp(-math.log(2) * max(0.0, age_days) / half_life_days))

    def retention_score(
        self, importance: float, context: float, stability: float,
        personal: float, emotion: float,
    ) -> float:
        return clamp(
            0.30 * importance + 0.20 * context + 0.20 * stability
            + 0.15 * personal + 0.15 * emotion
        )

    def retrieval_score(
        self, quality: float, retention_strength: float, usage: float,
        importance: float, context: float,
    ) -> float:
        return clamp(
            0.30 * quality + 0.25 * retention_strength + 0.20 * usage
            + 0.15 * importance + 0.10 * context
        )

    def compute(self, memory: Memory) -> tuple[float, float]:
        half_life = self.dynamic_half_life(memory.stability_multiplier)
        strength = self.retention_strength(memory.age_days, half_life)
        score = self.retrieval_score(
            memory.quality, strength, memory.usage_score,
            memory.importance, memory.context_score,
        )
        return strength, score

    def next_lifecycle(
        self, memory: Memory, strength: float
    ) -> str:
        if memory.lifecycle == Lifecycle.DELETED.value:
            return Lifecycle.DELETED.value
        if memory.protected:
            # 受保护记忆不会被普通自动遗忘流程直接删除。
            return memory.lifecycle if memory.lifecycle != Lifecycle.ACTIVE.value else (
                Lifecycle.STABLE.value if strength < 0.75 else Lifecycle.ACTIVE.value
            )
        if memory.lifecycle == Lifecycle.ACTIVE.value:
            if strength < 0.30:
                return Lifecycle.DORMANT.value
            if strength < 0.75 or memory.reinforcement >= 2:
                return Lifecycle.STABLE.value
            return Lifecycle.ACTIVE.value
        if memory.lifecycle == Lifecycle.STABLE.value:
            if strength < 0.25:
                return Lifecycle.DORMANT.value
            return Lifecycle.STABLE.value
        if memory.lifecycle == Lifecycle.DORMANT.value:
            if strength < 0.10:
                return Lifecycle.ARCHIVED.value
            if strength > 0.45:
                return Lifecycle.STABLE.value
            return Lifecycle.DORMANT.value
        return memory.lifecycle

    def can_auto_delete(self, memory: Memory) -> bool:
        if memory.protected or memory.mem_type == "personality":
            return False
        if memory.lifecycle == Lifecycle.ARCHIVED.value:
            return memory.mem_type == "working"
        return False


class ReinforcementPolicy:
    """强化等级 L0-L4 与生命周期独立。

    L4 核心记忆必须通过明确保护规则或授权获得，
    不能因为重复出现自动升级。
    """

    @staticmethod
    def next_level(current: int, *, independent_evidence: bool,
                   explicit_protection: bool = False) -> int:
        if not independent_evidence:
            return current
        if current >= 3:
            return 4 if explicit_protection else 3
        return current + 1


class ReviewScheduler:
    def __init__(self, intervals: tuple[int, ...] = DEFAULT_REVIEW_DAYS) -> None:
        self.intervals = intervals

    def schedule(self, memory: Memory) -> list[dict[str, Any]]:
        base = parse_iso(memory.created_at)
        return [
            {
                "interval_days": days,
                "due_at": (base + timedelta(days=days)).isoformat(timespec="seconds"),
            }
            for days in self.intervals
        ]

    def adaptive_intervals(self, reinforcement: int) -> tuple[int, ...]:
        factor = 1.0 + 0.25 * max(0, reinforcement)
        return tuple(int(days * factor) for days in self.intervals)


class LifecycleManager:
    def __init__(self, engine: RetentionEngine) -> None:
        self.engine = engine

    def evaluate(self, memory: Memory) -> tuple[str, str | None]:
        strength, _ = self.engine.compute(memory)
        next_stage = self.engine.next_lifecycle(memory, strength)
        if next_stage == memory.lifecycle:
            return next_stage, None
        return next_stage, f"retention_strength={strength:.3f}"


class RetrievalScorer:
    def __init__(self, engine: RetentionEngine) -> None:
        self.engine = engine

    def score(
        self, memory: Memory, lexical_relevance: float,
        emotion_adjustment: float = 1.0,
    ) -> tuple[float, dict[str, float]]:
        strength, base = self.engine.compute(memory)
        # 最终检索分 = MFRS 调用价值为主，叠加语义相关性与来源置信度。
        final = (
            0.55 * base
            + 0.30 * lexical_relevance
            + 0.15 * memory.confidence
        ) * emotion_adjustment
        components = {
            "mfrs_retrieval": round(base, 4),
            "lexical_relevance": round(lexical_relevance, 4),
            "confidence": round(memory.confidence, 4),
            "retention_strength": round(strength, 4),
            "emotion_adjustment": round(emotion_adjustment, 4),
        }
        return clamp(final), components


def record_lifecycle_event(
    db, memory_id: str, from_stage: str | None, to_stage: str,
    reason: str | None = None,
) -> None:
    from core.utils import new_id

    db.execute(
        """
        INSERT INTO memory_lifecycle
        (event_id, memory_id, from_stage, to_stage, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (new_id("mlc"), memory_id, from_stage, to_stage, reason, now_iso()),
    )
