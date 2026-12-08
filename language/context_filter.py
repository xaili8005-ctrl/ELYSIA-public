"""Deterministic, reversible context selection for model prompts."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import time

from core.utils import keywords

_CORRECTION = re.compile(r"说错|讲错|更正|纠正|不对|之前.{0,8}(?:错|算)|原定|其实是")
_REFERENCE = re.compile(r"刚才|刚刚|之前|上一句|上一条|那次|那个|那种|第二种|第[一二三四五六七八九十]|它|她|他")
_NEGATION = re.compile(r"不|没|无|非|别")
_PREFERENCE = re.compile(r"喜欢|爱|吃|喝|口味|偏好|讨厌")


@dataclass(frozen=True, slots=True)
class ContextItem:
    id: str
    role: str
    text: str
    stamp: float
    user: str = ""
    metadata: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True, slots=True)
class ContextSelection:
    items: tuple[ContextItem, ...]
    reasons: dict[str, list[str]]
    candidate_count: int
    selected_count: int
    input_chars: int
    dropped_count: int
    fallback_reason: str | None = None

    def as_dict(self):
        return {
            "enabled": True, "candidate_count": self.candidate_count,
            "selected_count": self.selected_count, "dropped_count": self.dropped_count,
            "input_chars": self.input_chars, "reasons": self.reasons,
            "fallback_reason": self.fallback_reason,
        }


def select_context(
    current_text: str,
    history: tuple[ContextItem, ...] | list[ContextItem],
    *,
    max_items: int,
    max_chars: int,
    now: float | None = None,
    quoted_id: str | None = None,
    user_id: str | None = None,
    item_overhead: int = 0,
) -> ContextSelection:
    max_items = max(1, int(max_items))
    max_chars = max(1, int(max_chars))
    # item_overhead 按每条入选历史消息计入字符预算。
    now = time.time() if now is None else now
    history = tuple(history)
    if not history:
        return ContextSelection((), {}, 0, 0, 0, 0)
    by_id = {item.id: item for item in history}
    protected: dict[str, list[str]] = {}
    if quoted_id in by_id:
        protected.setdefault(quoted_id, []).append("quoted")
    for item in history[-1:]:
        protected.setdefault(item.id, []).append("followup_chain")
    if _REFERENCE.search(current_text):
        for item in history[-4:]:
            protected.setdefault(item.id, []).append("reference_neighbor")
    if _CORRECTION.search(current_text):
        for item in history[-4:]:
            protected.setdefault(item.id, []).append("correction_context")
    for index, item in enumerate(history):
        if _CORRECTION.search(item.text):
            protected.setdefault(item.id, []).append("correction_original")
            if index:
                protected.setdefault(history[index - 1].id, []).append("correction_pair")
    if _NEGATION.search(current_text) or _PREFERENCE.search(current_text):
        for item in history:
            if _NEGATION.search(item.text):
                protected.setdefault(item.id, []).append("negation_original")
    if user_id and re.search(r"(^|[，。！？\s])我", current_text):
        for item in [candidate for candidate in history if candidate.user == user_id][-2:]:
            protected.setdefault(item.id, []).append("same_user")
    protected_items = [by_id[item_id] for item_id in protected]
    if len(protected_items) > max_items or sum(len(item.text) + item_overhead for item in protected_items) > max_chars:
        priority = {
            "quoted": 0, "correction_original": 1, "correction_pair": 1,
            "correction_context": 2, "negation_original": 2, "same_user": 3,
            "followup_chain": 4, "reference_neighbor": 5, "bounded_fallback": 6,
        }
        ordered = sorted(
            protected_items,
            key=lambda item: (min(priority.get(reason, 9) for reason in protected[item.id]), item.stamp, item.id),
        )
        selected = []
        remaining = max_chars
        for item in ordered:
            cost = len(item.text) + item_overhead
            if len(selected) >= max_items or cost > remaining:
                continue
            selected.append(item)
            remaining -= cost
        selected.sort(key=lambda item: (item.stamp, item.id))
        return ContextSelection(
            tuple(selected), {item.id: protected[item.id] for item in selected},
            len(history), len(selected), sum(len(item.text) for item in selected),
            len(history) - len(selected), "protected_budget_exceeded",
        )
    selected_ids = set(protected)
    selected = list(protected_items)
    remaining_chars = max_chars - sum(len(item.text) + item_overhead for item in selected)
    query = keywords(current_text)
    scored = []
    for item in history:
        if item.id in selected_ids:
            continue
        overlap = len(query & keywords(item.text))
        age = max(0.0, now - item.stamp)
        recency = max(0.0, 1.0 - age / 1800.0)
        same_user = bool(user_id and item.user == user_id)
        score = 5.0 * overlap + 2.0 * recency + (2.0 if same_user else 0.0)
        scored.append((score, item.stamp, item.id, item, overlap))
    scored.sort(key=lambda value: (-value[0], -value[1], value[2]))
    for score, _, item_id, item, overlap in scored:
        if len(selected) >= max_items or len(item.text) + item_overhead > remaining_chars:
            continue
        selected.append(item)
        selected_ids.add(item_id)
        remaining_chars -= len(item.text) + item_overhead
        reasons = ["relevance"]
        if overlap:
            reasons.append(f"keyword_overlap={overlap}")
        if score:
            reasons.append(f"score={score:.3f}")
        protected[item_id] = reasons
    selected.sort(key=lambda item: (item.stamp, item.id))
    return ContextSelection(
        tuple(selected), protected, len(history), len(selected),
        sum(len(item.text) for item in selected), len(history) - len(selected),
        "neighbor_fallback" if not scored else None,
    )
