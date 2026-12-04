"""Fixed-Flash task-difficulty audit; classification never changes the model."""
from __future__ import annotations

from dataclasses import dataclass


FLASH = "flash"
SIMPLE = "simple"
COMPLEX = "complex"

MULTI_STEP_TERMS = (
    "比较", "对比", "异同", "哪个更", "如何选择", "怎么选", "为什么",
    "推理", "证明", "步骤", "分别", "逐个", "所有", "每个", "跨材料",
    "汇总", "总结", "概括", "提取所有",
)
CONFLICT_TERMS = ("更正", "纠正", "之前说错", "矛盾", "冲突", "不一致")
HYPOTHESIS_TERMS = ("假如", "如果", "假设", "是否")
ATTRIBUTION_TERMS = ("他说", "她说", "说他", "说她", "转述", "据他说", "据她说")


@dataclass(frozen=True, slots=True)
class TaskFeatures:
    text: str = ""
    context_chars: int = 0
    context_items: int = 0
    has_image: bool = False
    has_file: bool = False
    requires_json: bool = False
    requires_citation: bool = False
    quoted: bool = False
    followup: bool = False
    correction: bool = False
    identity_sensitive: bool = False
    multi_material: bool = False


@dataclass(frozen=True, slots=True)
class RouteDecision:
    level: str
    route: str
    reasons: tuple[str, ...]

    def as_dict(self) -> dict:
        return {"level": self.level, "route": self.route, "reasons": list(self.reasons)}


def classify_task(features: TaskFeatures) -> RouteDecision:
    reasons: list[str] = []
    text = features.text.strip()
    if features.context_chars > 6000:
        reasons.append("context_over_6000_chars")
    if features.context_items > 12:
        reasons.append("context_over_12_items")
    if len(text) > 800:
        reasons.append("request_over_800_chars")
    if features.requires_json:
        reasons.append("strict_json_output")
    if features.requires_citation:
        reasons.append("citation_required")
    if features.followup:
        reasons.append("followup_resolution")
    if features.correction:
        reasons.append("information_correction")
    if features.identity_sensitive:
        reasons.append("identity_sensitive")
    if features.multi_material:
        reasons.append("multi_material")
    if features.has_file and any(term in text for term in MULTI_STEP_TERMS):
        reasons.append("file_multi_step")
    if any(term in text for term in MULTI_STEP_TERMS):
        reasons.append("multi_step_language")
    if any(term in text for term in CONFLICT_TERMS):
        reasons.append("conflict_language")
    if any(term in text for term in HYPOTHESIS_TERMS):
        reasons.append("hypothesis_language")
    if any(term in text for term in ATTRIBUTION_TERMS):
        reasons.append("reported_attribution")
    if features.has_image:
        reasons.append("image_requires_flash")

    level = COMPLEX if reasons else SIMPLE
    if level == SIMPLE:
        reasons.append("no_complexity_signals")
    reasons.append("fixed_flash")
    return RouteDecision(level=level, route=FLASH, reasons=tuple(dict.fromkeys(reasons)))
