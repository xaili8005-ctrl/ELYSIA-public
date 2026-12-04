"""梦境记忆桥（说明书 23、25.4、25.11 节）。

梦境残留、特殊梦境记忆与梦境衍生经验必须保持数据类别与来源标记分离。
本模块只负责以 DREAM 来源写入，不把梦境内容当作真实经历。
"""
from __future__ import annotations

from typing import Any

from core.utils import truncate
from memory.memory_manager import MemoryManager
from memory.memory_types import MemoryCandidate, MemoryType, ProtectionLevel, SourceType


class DreamMemoryBridge:
    def __init__(self, memory: MemoryManager) -> None:
        self.memory = memory

    def store_special_dream(
        self,
        dream: dict[str, Any],
        fragments: list[str],
        *,
        retention_mode: str = "full",
        privacy_level: str = "D2",
    ) -> dict[str, Any]:
        content = "梦境记录（非现实经历）：" + "；".join(
            fragment for fragment in fragments if fragment
        )
        candidate = MemoryCandidate(
            content=content,
            mem_type=MemoryType.EXPERIENCE.value,
            source_type=SourceType.DREAM.value,
            summary="特殊梦境：" + truncate("；".join(fragments), 100),
            source_ref=dream.get("dream_id"),
            confidence=0.4,
            importance=0.7 if retention_mode == "full" else 0.55,
            context_score=0.6,
            stability=0.6,
            personal=0.7,
            emotion=float(dream.get("emotion_intensity", 0.5)),
            quality=0.6,
            protection_level=ProtectionLevel.PROTECTED.value,
            privacy_level=privacy_level,
            tags=["dream", "special_dream", retention_mode],
            dream_id=dream.get("dream_id"),
        )
        return self.memory.write(candidate).to_public_dict()

    def store_dream_derived_experience(
        self, idea: str, dream_id: str, *, approved: bool = False
    ) -> dict[str, Any] | None:
        """梦境衍生经验必须先经清醒后的现实认知评估。"""
        if not approved:
            return None
        candidate = MemoryCandidate(
            content=idea,
            mem_type=MemoryType.EXPERIENCE.value,
            source_type=SourceType.DREAM.value,
            summary=truncate(idea, 100),
            source_ref=dream_id,
            confidence=0.35,
            importance=0.55,
            context_score=0.5,
            stability=0.4,
            personal=0.55,
            emotion=0.3,
            quality=0.5,
            tags=["dream_derived", "requires_reality_check"],
            dream_id=dream_id,
        )
        return self.memory.write(candidate).to_public_dict()
