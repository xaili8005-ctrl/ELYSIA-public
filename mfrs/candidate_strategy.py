"""Phase 4C candidate MFRS retention strategy for offline comparison.

Does NOT overwrite the production RetentionEngine in mfrs/retention_engine.py.
Evaluates:
    score = importance * time_decay(age_days, half_life) * helpful_boost(helpful_uses)
where:
- time_decay(t, H) = exp(-ln(2) * max(0, t) / H)
- helpful_boost(0) = 1.0 (new memories are never zeroed out for having 0 calls)
- helpful_boost(u) = min(boost_cap, 1.0 + alpha * ln(1 + u))
- Only verified helpful answer uses (`helpful_uses`) count; raw search recalls
  and model self-repetitions are ignored so wrong/noisy memories never grow
  stronger from mere retrieval.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from core.utils import clamp
from memory.memory_types import Lifecycle, Memory
from mfrs.retention_engine import RetentionEngine


@dataclass(frozen=True, slots=True)
class CandidateScoreBreakdown:
    retention_strength: float
    helpful_boost: float
    candidate_score: float
    effective_importance: float
    half_life_days: float


class CandidateRetentionStrategy:
    """Offline candidate formula: Importance × TimeDecay × CappedHelpfulBoost."""

    def __init__(
        self,
        *,
        half_life_days: float = 30.0,
        stability_min: float = 0.5,
        stability_max: float = 4.0,
        alpha: float = 0.18,
        boost_cap: float = 1.50,
    ) -> None:
        self.half_life_days = max(1.0, float(half_life_days))
        self.stability_min = float(stability_min)
        self.stability_max = float(stability_max)
        self.alpha = max(0.0, float(alpha))
        self.boost_cap = max(1.0, float(boost_cap))

    def dynamic_half_life(self, stability_multiplier: float) -> float:
        multiplier = clamp(stability_multiplier, self.stability_min, self.stability_max)
        return self.half_life_days * multiplier

    def time_decay(self, age_days: float, half_life_days: float) -> float:
        if half_life_days <= 0:
            return 0.0
        return clamp(math.exp(-math.log(2.0) * max(0.0, float(age_days)) / half_life_days))

    def helpful_boost(
        self,
        helpful_uses: int,
        *,
        raw_recalls: int = 0,
        model_self_echoes: int = 0,
    ) -> float:
        # 仅计入实际帮助回答的独立使用；普通检索命中与模型自述重复一律不加成。
        _ = (raw_recalls, model_self_echoes)
        valid_uses = max(0, int(helpful_uses))
        if valid_uses == 0:
            return 1.0
        raw_boost = 1.0 + self.alpha * math.log1p(valid_uses)
        return min(self.boost_cap, raw_boost)

    def score_parameters(
        self,
        *,
        importance: float,
        age_days: float,
        stability_multiplier: float = 1.0,
        helpful_uses: int = 0,
        raw_recalls: int = 0,
        model_self_echoes: int = 0,
    ) -> CandidateScoreBreakdown:
        eff_importance = clamp(float(importance), 0.05, 1.0)
        half_life = self.dynamic_half_life(stability_multiplier)
        decay = self.time_decay(age_days, half_life)
        boost = self.helpful_boost(
            helpful_uses,
            raw_recalls=raw_recalls,
            model_self_echoes=model_self_echoes,
        )
        # 允许有上限加成在不越过 [0, 1] 边界的前提下体现区分度
        score = clamp(eff_importance * decay * boost)
        return CandidateScoreBreakdown(
            retention_strength=round(decay, 6),
            helpful_boost=round(boost, 6),
            candidate_score=round(score, 6),
            effective_importance=round(eff_importance, 6),
            half_life_days=round(half_life, 4),
        )

    def evaluate_memory(
        self,
        memory: Memory,
        *,
        age_days: float | None = None,
        helpful_uses: int = 0,
    ) -> CandidateScoreBreakdown:
        return self.score_parameters(
            importance=memory.importance,
            age_days=memory.age_days if age_days is None else age_days,
            stability_multiplier=memory.stability_multiplier,
            helpful_uses=helpful_uses,
            raw_recalls=memory.access_count,
        )


def compare_mfrs_strategies(half_life_days: float = 30.0) -> dict[str, Any]:
    """Offline comparison between production RetentionEngine and CandidateRetentionStrategy."""
    original = RetentionEngine(half_life_days=half_life_days)
    candidate = CandidateRetentionStrategy(half_life_days=half_life_days)

    def orig_score(
        importance: float,
        quality: float,
        context: float,
        age_days: float,
        stability_mult: float,
        raw_recalls: int,
    ) -> float:
        hl = original.dynamic_half_life(stability_mult)
        strength = original.retention_strength(age_days, hl)
        # 现网 MemoryManager._mark_accessed 每次 search 命中都会 +0.02 usage_score（上限 1.0）
        simulated_usage = min(1.0, 0.02 * max(0, raw_recalls))
        return round(
            original.retrieval_score(quality, strength, simulated_usage, importance, context),
            6,
        )

    cases: list[dict[str, Any]] = []

    # 1. 新写入记忆（0 次调用，第 0 天）：验证不会因未调用被置零
    c1_orig = orig_score(0.65, 0.6, 0.5, age_days=0.0, stability_mult=1.0, raw_recalls=0)
    c1_cand = candidate.score_parameters(
        importance=0.65, age_days=0.0, helpful_uses=0, raw_recalls=0
    )
    cases.append({
        "case": "new_memory_zero_calls_day0",
        "description": "新记忆未调用（0 次检索/使用）：不得被置零",
        "original_score": c1_orig,
        "candidate_score": c1_cand.candidate_score,
        "candidate_boost": c1_cand.helpful_boost,
        "invariant_passed": c1_cand.candidate_score > 0.0 and c1_cand.helpful_boost == 1.0,
    })

    # 2. 错误/噪声记忆被反复词面命中 50 次但 0 次有效帮助回答
    c2_orig_0 = orig_score(0.40, 0.4, 0.4, age_days=3.0, stability_mult=1.0, raw_recalls=0)
    c2_orig_50 = orig_score(0.40, 0.4, 0.4, age_days=3.0, stability_mult=1.0, raw_recalls=50)
    c2_cand_0 = candidate.score_parameters(
        importance=0.40, age_days=3.0, helpful_uses=0, raw_recalls=0
    )
    c2_cand_50 = candidate.score_parameters(
        importance=0.40, age_days=3.0, helpful_uses=0, raw_recalls=50
    )
    cases.append({
        "case": "unhelpful_repeated_recall_50x",
        "description": "错误或无关记忆被反复召回 50 次（有效使用 0 次）：不得越召回越强",
        "original_score_0_recalls": c2_orig_0,
        "original_score_50_recalls": c2_orig_50,
        "original_inflated_delta": round(c2_orig_50 - c2_orig_0, 6),
        "candidate_score_0_recalls": c2_cand_0.candidate_score,
        "candidate_score_50_recalls": c2_cand_50.candidate_score,
        "candidate_inflated_delta": round(c2_cand_50.candidate_score - c2_cand_0.candidate_score, 6),
        "invariant_passed": c2_cand_50.candidate_score == c2_cand_0.candidate_score,
    })

    # 3. 模型重复自述 20 次（有效独立使用 0 次）
    c3_cand = candidate.score_parameters(
        importance=0.50, age_days=1.0, helpful_uses=0, model_self_echoes=20
    )
    cases.append({
        "case": "model_self_echo_20x",
        "description": "模型重复自述 20 次不作为独立证据加成",
        "candidate_boost": c3_cand.helpful_boost,
        "candidate_score": c3_cand.candidate_score,
        "invariant_passed": c3_cand.helpful_boost == 1.0,
    })

    # 4. 有效帮助回答的稳定偏好（第 1 / 3 / 7 / 30 天轨迹，以及上限截断检查）
    trajectory = []
    for day, helpful in ((1.0, 1), (3.0, 3), (7.0, 5), (30.0, 50)):
        bd = candidate.score_parameters(
            importance=0.65, age_days=day, helpful_uses=helpful, raw_recalls=helpful
        )
        trajectory.append({
            "day": day,
            "helpful_uses": helpful,
            "time_decay": bd.retention_strength,
            "helpful_boost": bd.helpful_boost,
            "candidate_score": bd.candidate_score,
            "original_score": orig_score(0.65, 0.6, 0.5, day, 1.0, helpful),
        })
    cap_respected = all(item["helpful_boost"] <= candidate.boost_cap for item in trajectory)
    cases.append({
        "case": "helpful_preference_trajectory_and_cap",
        "description": "有效调用加成有上限，且随时间保持可解释衰减",
        "boost_cap": candidate.boost_cap,
        "trajectory": trajectory,
        "invariant_passed": cap_respected and trajectory[-1]["helpful_boost"] == candidate.boost_cap,
    })

    all_passed = all(item["invariant_passed"] for item in cases)
    return {
        "half_life_days": half_life_days,
        "production_formula_modified": False,
        "all_invariants_passed": all_passed,
        "key_finding": (
            "原 MFRS 在每次 search 命中时累加 usage_score（50 次无效召回使检索分上升 +0.20）；"
            "候选策略仅统计经核实的实际帮助使用并设 1.50 上限，消除错误记忆因被反复召回而自我强化的风险。"
        ),
        "recommendation": "keep_production_until_phase2_data_ready_use_candidate_in_isolated_group_memory",
        "cases": cases,
    }
