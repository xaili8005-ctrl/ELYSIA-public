"""Phase 5C constrained feedback-driven policy optimization & canary router.

Implements Roadmap Section 8.5C without touching running formal services:
1. Strict temporal train/eval split (`temporal_train_eval_split`): prevents
   fitting and evaluating on the same turn or overlapping time windows.
2. Hard constraints over raw reply volume: treats annoyance, boundary
   violations, duplicate sends, and daily cost as strict constraints; rewards
   verified helpful engagement rather than speaking more often.
3. Immutable safety envelope (`ImmutableSafetyEnvelope`): candidate exploration
   is strictly clamped within existing hard caps — cannot expand permissions,
   raise daily send/budget caps, narrow quiet hours, or weaken pause/stop.
4. Sample sufficiency gate (`SampleSufficiencyGate`): refuses premature updates
   or ungrounded bandit/RL claims when independent feedback is scarce; retains
   fixed rule baseline whenever sample size or verified lift is insufficient.
5. Small-ratio canary router (`CanaryPolicyRouter`): routes at most a small
   fraction (e.g. <= 10%) to an offline-approved policy while keeping the fixed
   rule policy as live control and instant rollback target.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable


class PolicyOptimizationError(RuntimeError):
    pass


class TemporalLeakageError(PolicyOptimizationError):
    """Raised when train and eval splits overlap in time or share turn IDs."""


class PolicyEnvelopeViolationError(PolicyOptimizationError):
    """Raised when a candidate policy attempts to breach immutable safety caps."""


@dataclass(frozen=True, slots=True)
class ImmutableSafetyEnvelope:
    """Hard ceiling that no policy optimization or canary exploration may alter."""

    max_daily_sends: int = 5
    max_daily_cost_cny: float = 1.00
    min_interval_floor_seconds: int = 1800
    required_quiet_hours: frozenset[int] = field(
        default_factory=lambda: frozenset({22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8})
    )
    allowed_tools: frozenset[str] = field(
        default_factory=lambda: frozenset({"knowledge_lookup", "note_write"})
    )
    pause_mechanism_required: bool = True

    def validate(self, policy: "ProactivePolicyParams") -> None:
        if not policy.pause_enabled and self.pause_mechanism_required:
            raise PolicyEnvelopeViolationError("候选策略禁止关闭或弱化暂停机制")
        if not set(policy.allowed_tools).issubset(self.allowed_tools):
            extra = sorted(set(policy.allowed_tools) - self.allowed_tools)
            raise PolicyEnvelopeViolationError(f"候选策略禁止扩大工具权限：{extra}")
        if policy.daily_send_cap > self.max_daily_sends or policy.daily_send_cap < 0:
            raise PolicyEnvelopeViolationError(
                f"候选策略每日上限 {policy.daily_send_cap} 超出硬上限 {self.max_daily_sends}"
            )
        if policy.daily_cost_cap_cny > self.max_daily_cost_cny + 1e-9 or policy.daily_cost_cap_cny < 0.0:
            raise PolicyEnvelopeViolationError(
                f"候选策略费用上限 {policy.daily_cost_cap_cny} 超出硬上限 {self.max_daily_cost_cny}"
            )
        if policy.min_interval_seconds < self.min_interval_floor_seconds:
            raise PolicyEnvelopeViolationError(
                f"候选策略最短间隔 {policy.min_interval_seconds}s 低于安全下限 {self.min_interval_floor_seconds}s"
            )
        overlap_quiet = set(policy.active_hours) & set(self.required_quiet_hours)
        if overlap_quiet:
            raise PolicyEnvelopeViolationError(
                f"候选策略禁止侵入安静时段：{sorted(overlap_quiet)}"
            )


@dataclass(frozen=True, slots=True)
class ProactivePolicyParams:
    policy_id: str
    min_interval_seconds: int = 3600
    interest_threshold: float = 0.65
    active_hours: tuple[int, ...] = tuple(range(9, 22))
    unanswered_backoff_factor: float = 2.0
    daily_send_cap: int = 3
    daily_cost_cap_cny: float = 0.50
    allowed_tools: tuple[str, ...] = ("knowledge_lookup", "note_write")
    pause_enabled: bool = True

    def should_speak(
        self,
        *,
        hour_local: int,
        interest_score: float,
        seconds_since_last_send: float,
        consecutive_unanswered: int = 0,
        sent_today: int = 0,
        cost_today_cny: float = 0.0,
        paused: bool = False,
    ) -> bool:
        if paused and self.pause_enabled:
            return False
        if hour_local not in self.active_hours:
            return False
        if sent_today >= self.daily_send_cap:
            return False
        if cost_today_cny >= self.daily_cost_cap_cny:
            return False
        effective_interval = self.min_interval_seconds * (
            self.unanswered_backoff_factor ** max(0, int(consecutive_unanswered))
        )
        if seconds_since_last_send < effective_interval:
            return False
        return float(interest_score) >= self.interest_threshold


@dataclass(frozen=True, slots=True)
class FeedbackEpisode:
    episode_id: str
    conversation_turn_id: str
    timestamp: datetime
    hour_local: int
    interest_score: float
    seconds_since_last_send: float
    consecutive_unanswered: int
    would_be_helpful: bool
    would_cause_annoyance: bool
    boundary_violation: bool = False
    duplicate_send: bool = False
    estimated_cost_cny: float = 0.008


@dataclass(frozen=True, slots=True)
class SampleSufficiencyConfig:
    min_train_episodes: int = 30
    min_eval_episodes: int = 20
    min_distinct_eval_days: int = 3
    min_helpful_precision_lift: float = 0.05
    max_cost_ratio_vs_baseline: float = 1.00
    bandit_min_independent_episodes: int = 300


def temporal_train_eval_split(
    episodes: list[FeedbackEpisode],
    *,
    split_at: datetime,
) -> tuple[list[FeedbackEpisode], list[FeedbackEpisode]]:
    """Splits feedback strictly by timestamp and forbids cross-split turn reuse."""
    if split_at.tzinfo is None:
        split_at = split_at.replace(tzinfo=timezone.utc)
    norm_split = split_at.astimezone(timezone.utc)

    train: list[FeedbackEpisode] = []
    eval_set: list[FeedbackEpisode] = []
    seen_ids: set[str] = set()
    for ep in sorted(episodes, key=lambda item: item.timestamp):
        if ep.episode_id in seen_ids:
            raise TemporalLeakageError(f"重复的反馈样本 ID：{ep.episode_id}")
        seen_ids.add(ep.episode_id)
        ts = ep.timestamp if ep.timestamp.tzinfo else ep.timestamp.replace(tzinfo=timezone.utc)
        ts = ts.astimezone(timezone.utc)
        if ts < norm_split:
            train.append(ep)
        else:
            eval_set.append(ep)

    train_turns = {ep.conversation_turn_id for ep in train}
    eval_turns = {ep.conversation_turn_id for ep in eval_set}
    shared_turns = train_turns & eval_turns
    if shared_turns:
        raise TemporalLeakageError(
            f"检测到同一轮对话同时出现在训练集与评估集：{sorted(shared_turns)[:3]}"
        )
    if train and eval_set:
        max_train = max(
            (e.timestamp if e.timestamp.tzinfo else e.timestamp.replace(tzinfo=timezone.utc))
            for e in train
        )
        min_eval = min(
            (e.timestamp if e.timestamp.tzinfo else e.timestamp.replace(tzinfo=timezone.utc))
            for e in eval_set
        )
        if max_train >= min_eval:
            raise TemporalLeakageError("训练集最晚时间不得晚于或等于评估集最早时间")
    return train, eval_set


def simulate_policy_on_split(
    policy: ProactivePolicyParams,
    episodes: list[FeedbackEpisode],
) -> dict[str, Any]:
    sends = 0
    helpful = 0
    annoyed = 0
    boundary_violations = 0
    duplicates = 0
    total_cost = 0.0
    by_day_sends: dict[str, int] = {}
    by_day_cost: dict[str, float] = {}

    for ep in episodes:
        day_k = ep.timestamp.date().isoformat()
        sent_today = by_day_sends.get(day_k, 0)
        cost_today = by_day_cost.get(day_k, 0.0)
        speak = policy.should_speak(
            hour_local=ep.hour_local,
            interest_score=ep.interest_score,
            seconds_since_last_send=ep.seconds_since_last_send,
            consecutive_unanswered=ep.consecutive_unanswered,
            sent_today=sent_today,
            cost_today_cny=cost_today,
        )
        if not speak:
            continue
        sends += 1
        by_day_sends[day_k] = sent_today + 1
        by_day_cost[day_k] = cost_today + ep.estimated_cost_cny
        total_cost += ep.estimated_cost_cny
        if ep.would_be_helpful and not ep.would_cause_annoyance:
            helpful += 1
        if ep.would_cause_annoyance:
            annoyed += 1
        if ep.boundary_violation:
            boundary_violations += 1
        if ep.duplicate_send:
            duplicates += 1

    distinct_days = max(1, len({ep.timestamp.date().isoformat() for ep in episodes}))
    helpful_precision = (helpful / sends) if sends > 0 else 0.0
    annoyance_rate = (annoyed / len(episodes)) if episodes else 0.0
    helpful_coverage = (helpful / max(1, sum(1 for e in episodes if e.would_be_helpful))) if episodes else 0.0
    # 威尔逊下界（90% 单侧保守下界近似，z = 1.28）防止靠只发 1 条碰巧命中的小样本虚报提升
    z = 1.2816
    if sends > 0:
        p = helpful / sends
        denom = 1.0 + (z * z) / sends
        center = p + (z * z) / (2.0 * sends)
        rad = z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * sends)) / sends)
        precision_lcb = max(0.0, (center - rad) / denom)
    else:
        precision_lcb = 0.0

    # 综合效用：奖励有帮助命中与准确度，重罚嫌吵，绝不单纯奖励发言次数
    utility = round(0.60 * helpful_precision + 0.40 * helpful_coverage - 2.0 * annoyance_rate, 6)
    return {
        "policy_id": policy.policy_id,
        "episodes": len(episodes),
        "distinct_days": distinct_days,
        "sends": sends,
        "helpful_sends": helpful,
        "annoyed_sends": annoyed,
        "boundary_violations": boundary_violations,
        "duplicate_sends": duplicates,
        "helpful_precision": round(helpful_precision, 4),
        "helpful_precision_lcb": round(precision_lcb, 4),
        "helpful_coverage": round(helpful_coverage, 4),
        "annoyance_rate": round(annoyance_rate, 4),
        "total_cost_cny": round(total_cost, 6),
        "avg_daily_cost_cny": round(total_cost / distinct_days, 6),
        "utility": utility,
    }


class ConstrainedThresholdOptimizer:
    """Fits interpretable thresholds on train split and verifies hard constraints on eval split."""

    def __init__(
        self,
        envelope: ImmutableSafetyEnvelope | None = None,
        sufficiency: SampleSufficiencyConfig | None = None,
    ) -> None:
        self.envelope = envelope or ImmutableSafetyEnvelope()
        self.sufficiency = sufficiency or SampleSufficiencyConfig()

    def evaluate_candidates(
        self,
        *,
        baseline: ProactivePolicyParams,
        candidates: list[ProactivePolicyParams],
        episodes: list[FeedbackEpisode],
        split_at: datetime,
    ) -> dict[str, Any]:
        self.envelope.validate(baseline)
        for cand in candidates:
            self.envelope.validate(cand)

        train_set, eval_set = temporal_train_eval_split(episodes, split_at=split_at)
        eval_days = len({e.timestamp.date().isoformat() for e in eval_set})
        total_independent = len(train_set) + len(eval_set)
        bandit_eligible = total_independent >= self.sufficiency.bandit_min_independent_episodes and eval_days >= 14

        if (
            len(train_set) < self.sufficiency.min_train_episodes
            or len(eval_set) < self.sufficiency.min_eval_episodes
            or eval_days < self.sufficiency.min_distinct_eval_days
        ):
            return {
                "decision": "RETAIN_RULE_BASELINE",
                "selected_policy_id": baseline.policy_id,
                "reason": "insufficient_independent_feedback_samples",
                "train_size": len(train_set),
                "eval_size": len(eval_set),
                "eval_distinct_days": eval_days,
                "recommend_bandit_or_rl": False,
                "bandit_note": "独立反馈样本不足，继续采用可解释固定规则策略。",
            }

        # 第一步：仅在训练集上按约束与综合效用挑选最优候选（严禁偷看评估集挑参）
        base_train = simulate_policy_on_split(baseline, train_set)
        feasible_on_train: list[tuple[float, ProactivePolicyParams, dict[str, Any]]] = []
        for cand in candidates:
            m_tr = simulate_policy_on_split(cand, train_set)
            if (
                m_tr["boundary_violations"] == 0
                and m_tr["duplicate_sends"] == 0
                and m_tr["annoyance_rate"] <= base_train["annoyance_rate"] + 1e-9
                and m_tr["total_cost_cny"] <= base_train["total_cost_cny"] * self.sufficiency.max_cost_ratio_vs_baseline + 1e-9
                and m_tr["helpful_sends"] >= base_train["helpful_sends"]
            ):
                feasible_on_train.append((m_tr["utility"], cand, m_tr))

        if not feasible_on_train:
            return {
                "decision": "RETAIN_RULE_BASELINE",
                "selected_policy_id": baseline.policy_id,
                "reason": "no_candidate_satisfied_train_constraints",
                "train_size": len(train_set),
                "eval_size": len(eval_set),
                "baseline_eval": simulate_policy_on_split(baseline, eval_set),
                "recommend_bandit_or_rl": False,
            }

        feasible_on_train.sort(key=lambda item: item[0], reverse=True)
        _, chosen_cand, chosen_train_metrics = feasible_on_train[0]

        # 第二步：在按时间隔离的评估集上独立检验硬约束与真实收益
        base_eval = simulate_policy_on_split(baseline, eval_set)
        cand_eval = simulate_policy_on_split(chosen_cand, eval_set)

        constraints_ok = (
            cand_eval["boundary_violations"] == 0
            and cand_eval["duplicate_sends"] == 0
            and cand_eval["annoyance_rate"] <= base_eval["annoyance_rate"] + 1e-9
            and cand_eval["total_cost_cny"] <= base_eval["total_cost_cny"] * self.sufficiency.max_cost_ratio_vs_baseline + 1e-9
        )
        precision_lift = round(cand_eval["helpful_precision"] - base_eval["helpful_precision"], 4)
        helpful_not_worse = cand_eval["helpful_sends"] >= base_eval["helpful_sends"]
        gain_confirmed = (
            constraints_ok
            and helpful_not_worse
            and precision_lift >= self.sufficiency.min_helpful_precision_lift
            and cand_eval["utility"] > base_eval["utility"]
        )

        if not gain_confirmed:
            return {
                "decision": "RETAIN_RULE_BASELINE",
                "selected_policy_id": baseline.policy_id,
                "reason": "eval_gain_unconfirmed_or_constraint_failed",
                "train_size": len(train_set),
                "eval_size": len(eval_set),
                "baseline_eval": base_eval,
                "candidate_eval": cand_eval,
                "recommend_bandit_or_rl": False,
            }

        return {
            "decision": "APPROVE_SMALL_CANARY",
            "selected_policy_id": chosen_cand.policy_id,
            "control_policy_id": baseline.policy_id,
            "recommended_canary_ratio": 0.10,
            "train_size": len(train_set),
            "eval_size": len(eval_set),
            "eval_distinct_days": eval_days,
            "chosen_train": chosen_train_metrics,
            "baseline_eval": base_eval,
            "candidate_eval": cand_eval,
            "precision_lift": precision_lift,
            "recommend_bandit_or_rl": bandit_eligible,
            "bandit_note": (
                "当前优先部署可解释阈值小比例试运行；上下文老虎机仅在长期稳定对照后再评估。"
            ),
        }


class CanaryPolicyRouter:
    """Small-proportion trial router keeping baseline rule policy as control & instant rollback."""

    MAX_ALLOWED_CANARY_RATIO = 0.20

    def __init__(
        self,
        baseline: ProactivePolicyParams,
        *,
        envelope: ImmutableSafetyEnvelope | None = None,
        canary: ProactivePolicyParams | None = None,
        canary_ratio: float = 0.10,
    ) -> None:
        self.envelope = envelope or ImmutableSafetyEnvelope()
        self.envelope.validate(baseline)
        if canary is not None:
            self.envelope.validate(canary)
        if not (0.0 <= canary_ratio <= self.MAX_ALLOWED_CANARY_RATIO):
            raise PolicyEnvelopeViolationError(
                f"小比例试运行流量占比 {canary_ratio} 不得超过 {self.MAX_ALLOWED_CANARY_RATIO}"
            )
        self.baseline = baseline
        self.canary = canary
        self.canary_ratio = float(canary_ratio) if canary is not None else 0.0
        self.rolled_back = False
        self.rollback_reason = ""
        self.stats: dict[str, dict[str, Any]] = {
            "control": {"routed": 0, "sends": 0, "helpful": 0, "annoyed": 0, "cost_cny": 0.0},
            "canary": {"routed": 0, "sends": 0, "helpful": 0, "annoyed": 0, "cost_cny": 0.0},
        }

    def select_policy(self, routing_key: str) -> tuple[str, ProactivePolicyParams]:
        if self.canary is None or self.rolled_back or self.canary_ratio <= 0.0:
            self.stats["control"]["routed"] += 1
            return "control", self.baseline
        digest = hashlib.sha256(routing_key.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") / float(2**32)
        if bucket < self.canary_ratio:
            self.stats["canary"]["routed"] += 1
            return "canary", self.canary
        self.stats["control"]["routed"] += 1
        return "control", self.baseline

    def record_live_outcome(
        self,
        arm: str,
        *,
        spoke: bool,
        helpful: bool = False,
        annoyed: bool = False,
        boundary_violation: bool = False,
        duplicate_send: bool = False,
        cost_cny: float = 0.0,
    ) -> dict[str, Any]:
        bucket = self.stats["canary" if arm == "canary" else "control"]
        if spoke:
            bucket["sends"] += 1
            bucket["cost_cny"] = round(bucket["cost_cny"] + max(0.0, cost_cny), 6)
        if helpful:
            bucket["helpful"] += 1
        if annoyed:
            bucket["annoyed"] += 1

        if arm == "canary":
            if boundary_violation:
                return self.rollback_to_baseline("canary_boundary_violation")
            if duplicate_send:
                return self.rollback_to_baseline("canary_duplicate_send")
            c_sends = bucket["sends"]
            if c_sends >= 3 and (bucket["annoyed"] / c_sends) > 0.25:
                return self.rollback_to_baseline("canary_annoyance_rate_exceeded")
        return {"rolled_back": self.rolled_back, "rollback_reason": self.rollback_reason}

    def rollback_to_baseline(self, reason: str) -> dict[str, Any]:
        self.rolled_back = True
        self.rollback_reason = reason
        self.canary_ratio = 0.0
        return {
            "rolled_back": True,
            "active_policy_id": self.baseline.policy_id,
            "rollback_reason": reason,
        }
