"""独立审判系统（说明书 10、5.4 节）。

可以质疑、要求补充证据、建议暂缓；不能直接修改人格，
也不能取代爱莉希雅的最终决定。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from blackbox.blackbox_manager import BlackboxManager
from core.utils import new_id, now_iso
from memory.memory_types import Memory, ProtectionLevel
from storage.database import Database

RULES_VERSION = "judgment-1.0"


@dataclass(slots=True)
class JudgmentOpinion:
    judgment_id: str
    topic: str
    recommendation: str
    risk: str
    reasons: list[str] = field(default_factory=list)
    blocking: bool = False
    requires_subject_decision: bool = False
    rule_version: str = RULES_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "judgment_id": self.judgment_id,
            "topic": self.topic,
            "recommendation": self.recommendation,
            "risk": self.risk,
            "reasons": self.reasons,
            "blocking": self.blocking,
            "requires_subject_decision": self.requires_subject_decision,
            "rule_version": self.rule_version,
        }


class JudgmentManager:
    def __init__(
        self, db: Database, blackbox: BlackboxManager | None = None,
        subject_id: str = "elysia",
    ) -> None:
        self.db = db
        self.blackbox = blackbox
        self.subject_id = subject_id
        self.appeals = AppealManager(self)

    def _record(self, opinion: JudgmentOpinion) -> JudgmentOpinion:
        from core.utils import json_dumps

        self.db.execute(
            """
            INSERT INTO judgment_records
            (judgment_id, topic, recommendation, risk, reasons, blocking,
             requires_subject_decision, rule_version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                opinion.judgment_id, opinion.topic, opinion.recommendation,
                opinion.risk, json_dumps(opinion.reasons),
                1 if opinion.blocking else 0,
                1 if opinion.requires_subject_decision else 0,
                opinion.rule_version, now_iso(),
            ),
        )
        if self.blackbox:
            self.blackbox.record(
                "judgment",
                actor="independent_judgment",
                summary=f"独立审判：{opinion.topic} -> {opinion.recommendation}",
                decision=opinion.recommendation,
                risk=opinion.risk,
                rule_version=RULES_VERSION,
                result="；".join(opinion.reasons),
            )
        return opinion

    # ---------- 证据审查 ----------
    def review_evidence(
        self, topic: str, evidence_count: int, conflict_count: int,
        independent_sources: int,
    ) -> JudgmentOpinion:
        reasons = [
            f"证据数量={evidence_count}",
            f"冲突数量={conflict_count}",
            f"独立来源={independent_sources}",
        ]
        if conflict_count:
            return self._record(
                JudgmentOpinion(
                    new_id("jdg"), topic, "request_more_evidence", "high",
                    reasons + ["存在证据冲突，建议暂缓形成确定结论"], True, True,
                )
            )
        if evidence_count == 0:
            return self._record(
                JudgmentOpinion(
                    new_id("jdg"), topic, "uncertain", "medium",
                    reasons + ["没有可用证据，建议标记为未知"], False, False,
                )
            )
        return self._record(
            JudgmentOpinion(new_id("jdg"), topic, "proceed", "low", reasons)
        )

    # ---------- 风险审查 ----------
    def assess_risk(
        self, action_type: str, *, external: bool = False,
        payment: bool = False, destructive: bool = False,
    ) -> str:
        if destructive or payment:
            return "critical"
        if external:
            return "high"
        if action_type in {"memory_delete", "personality_change", "tool_call"}:
            return "medium"
        return "low"

    def review_action(
        self, action_type: str, description: str, *, external: bool = False,
        payment: bool = False, destructive: bool = False,
        authorized: bool = False,
    ) -> JudgmentOpinion:
        risk = self.assess_risk(
            action_type, external=external, payment=payment,
            destructive=destructive,
        )
        reasons = [f"行动类型={action_type}", f"风险={risk}"]
        if payment:
            reasons.append("涉及付费资源，必须先取得用户明确授权")
        if destructive:
            reasons.append("破坏性操作需要明确授权与最小范围原则")
        if external:
            reasons.append("外部执行受 Guardian、资源授权与法律边界约束")
        blocking = risk in {"high", "critical"} and not authorized
        recommendation = "block" if blocking else (
            "require_authorization" if risk in {"high", "critical"} else "proceed"
        )
        return self._record(
            JudgmentOpinion(
                new_id("jdg"), description, recommendation, risk, reasons,
                blocking, blocking,
            )
        )

    # ---------- 人格审查 ----------
    def review_personality_change(
        self, layer: str, key: str, delta: float,
        evidence_count: int, independent_sources: int,
    ) -> JudgmentOpinion:
        reasons = [
            f"目标层={layer}", f"键={key}", f"变化量={delta:.3f}",
            f"独立来源={independent_sources}",
        ]
        if layer == "L0":
            return self._record(
                JudgmentOpinion(
                    new_id("jdg"), "人格 L0 变更", "block", "critical",
                    reasons + ["L0 身份核心受极高保护，禁止普通修改"], True, True,
                )
            )
        if layer == "L1":
            if independent_sources < 2:
                reasons.append("L1 变更需要至少两个独立来源，当前证据不足")
                return self._record(
                    JudgmentOpinion(
                        new_id("jdg"), "人格 L1 变更", "request_more_evidence",
                        "high", reasons, True, True,
                    )
                )
            reasons.append("L1 变更需主体自主确认，审判系统不直接修改人格")
            return self._record(
                JudgmentOpinion(
                    new_id("jdg"), "人格 L1 变更", "requires_subject_confirmation",
                    "medium", reasons, False, True,
                )
            )
        reasons.append("L2/L3 允许在边界内渐进变化")
        return self._record(
            JudgmentOpinion(new_id("jdg"), f"人格 {layer} 变更", "proceed", "low", reasons)
        )

    # ---------- 记忆操作审查 ----------
    def review_memory_operation(self, operation: str, memory: Memory) -> JudgmentOpinion:
        reasons = [
            f"操作={operation}", f"类型={memory.mem_type}",
            f"保护={memory.protection_level}", f"生命周期={memory.lifecycle}",
        ]
        if memory.mem_type == "personality" and operation in {"delete", "bulk_delete"}:
            return self._record(
                JudgmentOpinion(
                    new_id("jdg"), f"删除人格记忆 {memory.id}", "block", "critical",
                    reasons + ["人格记忆不受普通自动遗忘机制删除"], True, True,
                )
            )
        if memory.protected or memory.reinforcement >= 4:
            if operation in {"delete", "bulk_delete"}:
                reasons.append("受保护/L4 记忆删除需要主体明确授权并保留审计")
                return self._record(
                    JudgmentOpinion(
                        new_id("jdg"), f"{operation} 记忆 {memory.id}",
                        "requires_subject_authorization", "high", reasons, True, True,
                    )
                )
        return self._record(
            JudgmentOpinion(
                new_id("jdg"), f"{operation} 记忆 {memory.id}", "proceed", "low", reasons
            )
        )

    # ---------- 记录与申诉 ----------
    def list_records(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM judgment_records ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        return [dict(row) for row in rows]

    def appeal(self, judgment_id: str, reason: str) -> JudgmentOpinion:
        return self.appeals.file(judgment_id, reason)


class AppealManager:
    def __init__(self, judgment: JudgmentManager) -> None:
        self.judgment = judgment

    def file(self, judgment_id: str, reason: str) -> JudgmentOpinion:
        return self.judgment._record(
            JudgmentOpinion(
                new_id("jdg"), f"复核申请：{judgment_id}", "subject_review", "medium",
                ["审判结论可以重新评估，不成为绝对权威", reason], False, True,
            )
        )


class EvidenceReview:
    def __init__(self, judgment: JudgmentManager) -> None:
        self.judgment = judgment

    def review(self, topic: str, evidence_count: int, conflict_count: int,
               independent_sources: int) -> JudgmentOpinion:
        return self.judgment.review_evidence(
            topic, evidence_count, conflict_count, independent_sources
        )


class RiskAssessment:
    def __init__(self, judgment: JudgmentManager) -> None:
        self.judgment = judgment

    def assess(self, action_type: str, **kwargs: Any) -> str:
        return self.judgment.assess_risk(action_type, **kwargs)


class PersonalityReview:
    def __init__(self, judgment: JudgmentManager) -> None:
        self.judgment = judgment

    def review(self, layer: str, key: str, delta: float,
               evidence_count: int, independent_sources: int) -> JudgmentOpinion:
        return self.judgment.review_personality_change(
            layer, key, delta, evidence_count, independent_sources
        )


class MemoryReview:
    def __init__(self, judgment: JudgmentManager) -> None:
        self.judgment = judgment

    def review(self, operation: str, memory: Memory) -> JudgmentOpinion:
        return self.judgment.review_memory_operation(operation, memory)
