"""记忆类型与数据模型（说明书 8.1、8.3、8.4、23、25 节）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from core.utils import json_loads, parse_iso, now


class MemoryType(str, Enum):
    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    USER = "user"
    EXPERIENCE = "experience"
    PERSONALITY = "personality"


class Lifecycle(str, Enum):
    ACTIVE = "ACTIVE"
    STABLE = "STABLE"
    DORMANT = "DORMANT"
    ARCHIVED = "ARCHIVED"
    DELETED = "DELETED"


class SourceType(str, Enum):
    REPORTED = "REPORTED"
    USER_PROVIDED = "USER_PROVIDED"
    EXTERNAL_VERIFIED = "EXTERNAL_VERIFIED"
    SYSTEM_INFERENCE = "SYSTEM_INFERENCE"
    HYPOTHESIS = "HYPOTHESIS"
    DREAM = "DREAM"
    MIXED_SOURCE = "MIXED_SOURCE"
    UNKNOWN = "UNKNOWN"


class TrustState(str, Enum):
    CONFIDENT = "CONFIDENT"
    UNCERTAIN = "UNCERTAIN"
    CONFLICTED = "CONFLICTED"
    UNKNOWN = "UNKNOWN"


class ProtectionLevel(str, Enum):
    NORMAL = "normal"
    PROTECTED = "protected"
    CORE = "core"


REAL_SOURCE_TYPES = {
    SourceType.USER_PROVIDED.value,
    SourceType.EXTERNAL_VERIFIED.value,
}
GROUP_LEARNING_SCOPE = "scope:group_learning"


@dataclass(slots=True)
class Memory:
    id: str
    subject_id: str
    mem_type: str
    content: str
    summary: str
    source_type: str
    source_ref: str | None
    confidence: float
    importance: float
    context_score: float
    stability: float
    personal: float
    emotion: float
    quality: float
    usage_score: float
    retention_strength: float
    stability_multiplier: float
    retention_score: float
    retrieval_score: float
    lifecycle: str
    reinforcement: int
    protection_level: str
    privacy_level: str
    tags: list[str]
    evidence: list[str]
    version: int
    created_at: str
    updated_at: str
    last_accessed_at: str | None
    access_count: int
    scene_domain: str = "daily"

    @classmethod
    def from_row(cls, row: Any) -> "Memory":
        data = dict(row)
        return cls(
            id=data["id"],
            subject_id=data["subject_id"],
            mem_type=data["mem_type"],
            content=data["content"],
            summary=data.get("summary") or "",
            source_type=data["source_type"],
            source_ref=data.get("source_ref"),
            confidence=float(data["confidence"]),
            importance=float(data["importance"]),
            context_score=float(data["context_score"]),
            stability=float(data["stability"]),
            personal=float(data["personal"]),
            emotion=float(data["emotion"]),
            quality=float(data["quality"]),
            usage_score=float(data["usage_score"]),
            retention_strength=float(data["retention_strength"]),
            stability_multiplier=float(data["stability_multiplier"]),
            retention_score=float(data["retention_score"]),
            retrieval_score=float(data["retrieval_score"]),
            lifecycle=data["lifecycle"],
            reinforcement=int(data["reinforcement"]),
            protection_level=data["protection_level"],
            privacy_level=data["privacy_level"],
            tags=json_loads(data.get("tags"), []) or [],
            evidence=json_loads(data.get("evidence"), []) or [],
            version=int(data.get("version") or 1),
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            last_accessed_at=data.get("last_accessed_at"),
            access_count=int(data["access_count"]),
            scene_domain=data.get("scene_domain", "daily"),
        )

    @property
    def age_days(self) -> float:
        return max(0.0, (now() - parse_iso(self.created_at)).total_seconds() / 86400)

    @property
    def protected(self) -> bool:
        return self.protection_level in {
            ProtectionLevel.PROTECTED.value,
            ProtectionLevel.CORE.value,
        } or self.mem_type == MemoryType.PERSONALITY.value

    def preview(self, limit: int = 100) -> str:
        text = self.summary or self.content
        return text if len(text) <= limit else text[: limit - 1] + "…"

    @property
    def is_group_learning(self) -> bool:
        return GROUP_LEARNING_SCOPE in self.tags

    @property
    def is_context_only(self) -> bool:
        from memory.dialogue_context import classify_dialogue

        return (
            self.source_type == SourceType.REPORTED.value
            or any(tag in self.tags for tag in (
                "context:hypothesis", "context:reported", "context:conditional",
                "context:uncertain", "context:non_assertion", "context:correction_pending",
                "context:retracted", "context:unparsed", "context:question",
            ))
            or ("conversation" in self.tags and "context:correction" not in self.tags
                and classify_dialogue(self.content).kind in {"reported", "hypothesis"})
        )

    @property
    def assertion_text(self) -> str:
        return self.summary if "context:correction" in self.tags else self.content

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.mem_type,
            "summary": self.summary,
            "content": self.content,
            "source_type": self.source_type,
            "source_ref": self.source_ref,
            "confidence": self.confidence,
            "lifecycle": self.lifecycle,
            "reinforcement": self.reinforcement,
            "protection": self.protection_level,
            "privacy": self.privacy_level,
            "tags": self.tags,
            "evidence": self.evidence,
            "version": self.version,
            "created_at": self.created_at,
            "retention_strength": round(self.retention_strength, 4),
            "retention_score": round(self.retention_score, 4),
            "retrieval_score": round(self.retrieval_score, 4),
        }


@dataclass(slots=True)
class MemoryCandidate:
    content: str
    mem_type: str
    source_type: str
    summary: str = ""
    source_ref: str | None = None
    confidence: float = 0.5
    importance: float = 0.5
    context_score: float = 0.5
    stability: float = 0.5
    personal: float = 0.5
    emotion: float = 0.0
    quality: float = 0.5
    usage_score: float = 0.0
    stability_multiplier: float = 1.0
    protection_level: str = ProtectionLevel.NORMAL.value
    privacy_level: str = "normal"
    tags: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    dream_id: str | None = None
    correction_target: str | None = None
    scene_domain: str | None = None


@dataclass(slots=True)
class RetrievedMemory:
    memory: Memory
    score: float
    relevance: float
    components: dict[str, float]
    reasons: list[str] = field(default_factory=list)

    def as_context(self) -> dict[str, Any]:
        if self.memory.privacy_level == "D3":
            return {
                "id": self.memory.id, "summary": "存在一段私人梦境",
                "type": "dream", "confidence": 0.0,
                "source_type": self.memory.source_type, "protected": True,
            }
        return {
            "id": self.memory.id,
            "summary": self.memory.preview(160),
            "content": self.memory.content,
            "source_type": self.memory.source_type,
            "confidence": self.memory.confidence,
            "type": self.memory.mem_type,
            "lifecycle": self.memory.lifecycle,
            "score": round(self.score, 4),
            "protected": self.memory.protected,
            "tags": self.memory.tags,
        }
