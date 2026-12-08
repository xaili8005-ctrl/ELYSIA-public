"""MSM 记忆主权机制（说明书 14、15、17、40 节）。

核心约束：
- 外部主体不得绕过爱莉希雅直接访问内部记忆库；
- 所有外部访问必须经过唯一入口：记忆访问控制网关；
- 访问等级 A0-A4，A4 不意味着访问全部记忆；
- 用户浏览记忆也需要爱莉希雅审核；
- 主体可自主拒绝，且无需解释；
- 删除申请不能直接触发删除；
- 网关/评判/黑匣故障时采取安全默认策略。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable

from blackbox.blackbox_manager import BlackboxManager
from core.utils import new_id, now, now_iso, parse_iso, truncate
from memory.memory_manager import MemoryManager
from memory.memory_types import Lifecycle, Memory, MemoryType, ProtectionLevel
from storage.database import Database

LEVELS = ["A0", "A1", "A2", "A3", "A4"]
LEVEL_RANK = {level: index for index, level in enumerate(LEVELS)}
DREAM_PRIVACY_LEVELS = ["D0", "D1", "D2", "D3"]


@dataclass(slots=True)
class AccessRequest:
    requester: str
    requester_kind: str
    purpose: str
    target_ids: list[str]
    requested_level: str = "A1"
    scope: str = "summary"
    duration_hours: float = 0.0
    request_id: str = field(default_factory=lambda: new_id("mar"))
    created_at: str = field(default_factory=now_iso)


@dataclass(slots=True)
class AccessEvaluation:
    max_level: str
    sensitivity: str
    risk: str
    reasons: list[str]
    requires_subject: bool = True
    evaluator_ok: bool = True
    note: str = ""


@dataclass(slots=True)
class SubjectDecision:
    choice: str  # agree / partial / summary / defer / refuse
    note: str = ""
    granted_level: str | None = None
    allowed_ids: list[str] | None = None
    duration_hours: float | None = None


@dataclass(slots=True)
class AccessResult:
    request_id: str
    decision: str
    granted_level: str | None
    items: list[dict[str, Any]]
    reason: str
    consent_id: str | None = None
    audit_event_id: str | None = None
    requires_subject_decision: bool = False


class MemoryAccessEvaluator:
    """根据记忆保护等级、梦境隐私和申请者类型给出上限建议。"""

    def evaluate(
        self, request: AccessRequest, memories: list[Memory]
    ) -> AccessEvaluation:
        reasons: list[str] = []
        if not memories:
            return AccessEvaluation(
                "A0", "unknown", "medium", ["目标记忆不存在"], True,
                note="不存在的目标默认拒绝",
            )
        if any(mem.privacy_level == "D3" for mem in memories):
            return AccessEvaluation("A0", "dream", "high", ["D3 梦境仅可通过主体梦境入口访问"], True)
        if any(mem.protection_level == ProtectionLevel.CORE.value for mem in memories):
            return AccessEvaluation(
                "A0", "core", "high", ["包含核心保护记忆"], True
            )
        if any(mem.mem_type == MemoryType.PERSONALITY.value for mem in memories):
            reasons.append("包含人格记忆")
            return AccessEvaluation("A0", "core", "high", reasons, True)
        if any(
            mem.privacy_level in {"D2", "D3"} or mem.source_type == "DREAM"
            for mem in memories
        ):
            reasons.append("包含梦境保护内容")
            max_level = "A1"
            sensitivity = "dream"
        elif any(mem.protected for mem in memories):
            reasons.append("包含受保护记忆")
            max_level = "A1"
            sensitivity = "protected"
        else:
            reasons.append("表层记忆")
            max_level = "A2"
            sensitivity = "surface"

        if request.requester_kind in {"ai", "tool"}:
            max_level = "A1"
            reasons.append("跨 AI/工具只能获得摘要级内容")
        elif request.requester_kind == "developer":
            max_level = "A0" if sensitivity == "core" else "A1"
            reasons.append("开发者默认仅摘要，且不绕过主体审核")

        requested = request.requested_level if request.requested_level in LEVEL_RANK else "A0"
        max_level = LEVELS[min(LEVEL_RANK[max_level], LEVEL_RANK[requested])]
        risk = "high" if sensitivity in {"core", "dream"} else "medium"
        return AccessEvaluation(max_level, sensitivity, risk, reasons, True)


class MemoryRefusal:
    """人格自主拒绝权：可以单纯因为不愿意而拒绝，无需解释。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def exercise(
        self, request: AccessRequest, subject_id: str, note: str = ""
    ) -> SubjectDecision:
        self.db.execute(
            """
            INSERT INTO subject_decisions
            (decision_id, decision_type, request_id, choice, note, created_at)
            VALUES (?, 'memory_access', ?, 'refuse', ?, ?)
            """,
            (new_id("sd"), request.request_id, note, now_iso()),
        )
        return SubjectDecision(choice="refuse", note=note)


class MemoryDisclosure:
    @staticmethod
    def build(
        memories: list[Memory], granted_level: str, allowed_ids: list[str] | None
    ) -> list[dict[str, Any]]:
        if granted_level in {"A0", None}:
            return []
        allowed = set(allowed_ids) if allowed_ids is not None else None
        items: list[dict[str, Any]] = []
        for memory in memories:
            if memory.is_group_learning or (memory.privacy_level == "D3" and granted_level != "A4"):
                continue
            if allowed is not None and memory.id not in allowed:
                continue
            if granted_level == "A1":
                mem_type = memory.mem_type
                if mem_type not in {kind.value for kind in MemoryType}:
                    mem_type = "unknown"
                summary = "存在一条用户记忆" if mem_type == MemoryType.USER.value else "存在一条记忆"
                items.append({"id": memory.id, "type": mem_type, "summary": summary})
                continue
            item = {
                "id": memory.id,
                "type": memory.mem_type,
                "source_type": memory.source_type,
                "protection": memory.protection_level,
                "lifecycle": memory.lifecycle,
                "summary": memory.summary or truncate(memory.content, 120),
            }
            if granted_level in {"A2", "A3", "A4"}:
                item["content"] = memory.content
            items.append(item)
        return items


class MemoryConsent:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(
        self,
        request_id: str,
        granted_level: str,
        allowed_ids: list[str],
        scope: str,
        duration_hours: float,
    ) -> str:
        consent_id = new_id("consent")
        issued = now()
        expires = (
            (issued + timedelta(hours=duration_hours)).isoformat(timespec="seconds")
            if duration_hours > 0
            else None
        )
        from core.utils import json_dumps

        self.db.execute(
            """
            INSERT INTO memory_permissions
            (consent_id, request_id, granted_level, allowed_ids, scope, issued_at,
             expires_at, revoked)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                consent_id, request_id, granted_level, json_dumps(allowed_ids),
                scope, issued.isoformat(timespec="seconds"), expires,
            ),
        )
        return consent_id

    def validate(self, consent_id: str, memory_id: str) -> tuple[bool, str]:
        from core.utils import json_loads

        row = self.db.query_one(
            "SELECT * FROM memory_permissions WHERE consent_id = ?", (consent_id,)
        )
        if not row:
            return False, "授权不存在"
        if row["revoked"]:
            return False, "授权已撤回"
        if row["expires_at"] and now() >= parse_iso(row["expires_at"]):
            return False, "授权已到期"
        allowed = json_loads(row["allowed_ids"], []) or []
        if memory_id not in allowed:
            return False, "授权范围不包含该记忆"
        return True, "ok"


class DreamProtectionPolicy:
    """梦境隐私主权（说明书 24 节）。"""

    LEVEL_DESCRIPTION = {
        "D0": "梦境存在状态、会话编号等最小元数据",
        "D1": "梦境摘要和分类",
        "D2": "场景、声音、人物和情节",
        "D3": "高度私人、强烈情感或特殊意义的梦境",
    }

    def check(
        self, dream: dict[str, Any], requester_kind: str, requested_level: str
    ) -> tuple[bool, str]:
        privacy = dream.get("privacy_level", "D2")
        if requester_kind == "guardian":
            return False, "Guardian 不具有常规梦境读取权"
        if privacy == "D3" and requested_level != "A4":
            return False, "D3 梦境需要主体特定授权"
        if requester_kind in {"ai", "tool", "developer"} and requested_level not in {"A1"}:
            return False, "外部 AI/工具只能获得梦境摘要"
        return True, "需要爱莉希雅审核"


class MemoryDeletionEvaluator:
    """删除评估考虑保护等级、生命周期、情绪与人格连续性。"""

    def evaluate(self, memory: Memory, emotion: dict[str, float] | None = None) -> dict[str, Any]:
        emotion = emotion or {}
        if memory.mem_type == MemoryType.PERSONALITY.value or (
            memory.protection_level == ProtectionLevel.CORE.value
        ):
            return {
                "recommendation": "refuse",
                "options": ["refuse", "seal"],
                "reason": "人格记忆/核心记忆受保护，不能通过普通删除申请处理",
                "notify_user": False,
            }
        if memory.protected:
            return {
                "recommendation": "archive_or_seal",
                "options": ["partial", "defer", "archive", "seal", "refuse"],
                "reason": "受保护记忆优先归档/封存，完整删除需主体明确授权",
                "notify_user": True,
            }
        if memory.mem_type == MemoryType.WORKING.value:
            return {
                "recommendation": "allow_delete",
                "options": ["full_delete", "defer", "keep"],
                "reason": "日常短时记忆可自主删除",
                "notify_user": False,
            }
        long_term = parse_iso(memory.created_at) < now() - timedelta(days=30)
        return {
            "recommendation": "evaluate_with_subject",
            "options": ["full_delete", "partial", "defer", "archive", "seal", "keep"],
            "reason": "中长期/长期记忆由主体评估后决定",
            "notify_user": long_term,
        }


class MemoryDeletionManager:
    def __init__(self, memory: MemoryManager) -> None:
        self.memory = memory

    def execute(self, memory: Memory, decision: str, *, subject_id: str,
                reason: str) -> dict[str, Any]:
        if memory.is_group_learning:
            return {"deleted": False, "reason": "群学习记忆只能通过群审阅接口撤销"}
        if decision == "full_delete":
            return self.memory.delete(
                memory.id, reason=reason, authorized_by=subject_id, force=True
            )
        if decision == "archive":
            self.memory.archive(memory.id, reason=reason)
            return {"deleted": False, "archived": True, "memory_id": memory.id}
        if decision == "seal":
            self.memory.grant_protection(
                memory.id, ProtectionLevel.CORE.value, authorized_by=subject_id
            )
            return {"deleted": False, "sealed": True, "memory_id": memory.id}
        if decision == "partial":
            self.memory.archive(memory.id, reason=f"部分保留：{reason}")
            return {"deleted": False, "partially_retained": True, "memory_id": memory.id}
        if decision == "defer":
            return {"deleted": False, "deferred": True, "memory_id": memory.id}
        return {"deleted": False, "kept": True, "memory_id": memory.id}


class MemoryAccessGateway:
    """唯一外部记忆访问入口。"""

    def __init__(
        self,
        db: Database,
        memory: MemoryManager,
        blackbox: BlackboxManager,
        subject_id: str = "elysia",
    ) -> None:
        self.db = db
        self.memory = memory
        self.blackbox = blackbox
        self.subject_id = subject_id
        self.evaluator = MemoryAccessEvaluator()
        self.disclosure = MemoryDisclosure()
        self.consent = MemoryConsent(db)
        self.refusal = MemoryRefusal(db)
        self.dream_policy = DreamProtectionPolicy()
        self.gateway_healthy = True
        self.evaluator_healthy = True
        self.decision_provider: Callable[[AccessRequest, AccessEvaluation], SubjectDecision] | None = None

    def _audit(self, request: AccessRequest, decision: str, level: str | None,
               reason: str, risk: str, result: str) -> str | None:
        return self.blackbox.record(
            "memory_access_request",
            actor=request.requester,
            summary=f"{request.requester_kind} 申请访问 {len(request.target_ids)} 条记忆",
            decision=decision,
            risk=risk,
            evidence_refs=[request.request_id],
            result=result,
            payload={
                "purpose": request.purpose,
                "scope": request.scope,
                "requested_level": request.requested_level,
                "granted_level": level,
                "reason": reason,
            },
        )

    def _deny(self, request: AccessRequest, reason: str, risk: str, *,
              requires_subject: bool = False) -> AccessResult:
        audit_id = self._audit(request, "deny", None, reason, risk, "denied")
        self._persist_request(request, "DENIED", None, reason, None, audit_id)
        return AccessResult(
            request_id=request.request_id,
            decision="deny",
            granted_level=None,
            items=[],
            reason=reason,
            audit_event_id=audit_id,
            requires_subject_decision=requires_subject,
        )

    def _persist_request(self, request: AccessRequest, decision: str,
                         level: str | None, reason: str,
                         consent_id: str | None, audit_id: str | None) -> None:
        from core.utils import json_dumps

        self.db.execute(
            """
            INSERT INTO memory_access_requests
            (request_id, requester, requester_kind, purpose, target_ids,
             requested_level, scope, duration_hours, created_at, decision,
             granted_level, reason, consent_id, audit_event_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.request_id, request.requester, request.requester_kind,
                request.purpose, json_dumps(request.target_ids),
                request.requested_level, request.scope, request.duration_hours,
                request.created_at, decision, level, reason, consent_id, audit_id,
            ),
        )

    def handle(self, request: AccessRequest) -> AccessResult:
        if not self.gateway_healthy:
            return self._deny(request, "网关故障：默认拒绝外部记忆访问", "high")
        if not self.evaluator_healthy:
            return self._deny(request, "评判系统故障：暂停新的披露", "high")
        if not self.blackbox.healthy:
            return self._deny(request, "黑匣故障：暂停高敏感访问", "high")

        memories: list[Memory] = []
        for memory_id in request.target_ids:
            try:
                memory = self.memory.get(memory_id)
            except KeyError:
                continue
            if not memory.is_group_learning:
                memories.append(memory)
        evaluation = self.evaluator.evaluate(request, memories)
        if evaluation.max_level == "A0":
            return self._deny(
                request, "；".join(evaluation.reasons) or "默认拒绝",
                evaluation.risk, requires_subject=False,
            )

        provider = self.decision_provider
        subject_decision = (
            provider(request, evaluation) if provider else SubjectDecision("refuse")
        )
        choice = getattr(subject_decision, "choice", None)
        if choice not in {"agree", "partial", "summary", "defer", "refuse"}:
            return self._deny(request, "主体决策值无效，默认拒绝", "high")
        if choice == "refuse":
            self.refusal.exercise(request, self.subject_id, subject_decision.note)
            return self._deny(request, "爱莉希雅自主拒绝（无需解释）", "medium")
        if choice == "defer":
            audit_id = self._audit(request, "defer", None, "主体暂缓决定", "medium", "deferred")
            self._persist_request(request, "DEFERRED", None, "主体暂缓决定", None, audit_id)
            return AccessResult(
                request_id=request.request_id, decision="defer",
                granted_level=None, items=[], reason="主体暂缓决定",
                audit_event_id=audit_id, requires_subject_decision=True,
            )

        granted = subject_decision.granted_level or evaluation.max_level
        if granted not in LEVEL_RANK:
            return self._deny(request, "主体批准等级无效，默认拒绝", "high")
        if choice == "summary":
            granted = "A1"
        elif choice == "partial":
            granted = "A2" if LEVEL_RANK[granted] >= 2 else granted
        granted = LEVELS[min(LEVEL_RANK[granted], LEVEL_RANK[evaluation.max_level])]
        if granted == "A0":
            return self._deny(request, "主体批准范围为空", "medium")

        allowed_ids = (
            [mem.id for mem in memories]
            if subject_decision.allowed_ids is None
            else list(subject_decision.allowed_ids)
        )
        allowed_ids = [mid for mid in allowed_ids if any(m.id == mid for m in memories)]
        if not allowed_ids:
            return self._deny(request, "批准范围不包含任何目标记忆", "medium")
        original_by_id = {memory.id: memory for memory in memories}
        with self.db.locked():
            current_memories: list[Memory] = []
            for memory_id in allowed_ids:
                original = original_by_id.get(memory_id)
                if original is None:
                    continue
                try:
                    current = self.memory.get(memory_id)
                except KeyError:
                    continue
                if current.is_group_learning:
                    continue
                if current.lifecycle != original.lifecycle:
                    continue
                if current.protection_level != original.protection_level:
                    continue
                if current.version != original.version:
                    continue
                current_memories.append(current)
            if not current_memories:
                return self._deny(request, "授权后目标记忆状态已变化", "high")
            allowed_ids = [memory.id for memory in current_memories]
            items = self.disclosure.build(current_memories, granted, allowed_ids)
        duration = (
            subject_decision.duration_hours
            if subject_decision.duration_hours is not None
            else request.duration_hours
        )
        audit_id = self._audit(
            request, "allow", granted,
            "；".join(evaluation.reasons), evaluation.risk,
            f"披露 {len(items)} 条",
        )
        if not audit_id:
            return self._deny(request, "黑匣写入失败，无法披露记忆", "high")
        consent_id = self.consent.create(
            request.request_id, granted, allowed_ids,
            "summary" if granted == "A1" else request.scope, duration,
        )
        self._persist_request(
            request, "ALLOWED", granted, "；".join(evaluation.reasons),
            consent_id, audit_id,
        )
        return AccessResult(
            request_id=request.request_id,
            decision="allow" if choice == "agree" else choice,
            granted_level=granted,
            items=items,
            reason=subject_decision.note or "主体审核通过",
            consent_id=consent_id,
            audit_event_id=audit_id,
        )


class MSMManager:
    def __init__(
        self, db: Database, memory: MemoryManager, blackbox: BlackboxManager,
        subject_id: str = "elysia",
    ) -> None:
        self.db = db
        self.memory = memory
        self.blackbox = blackbox
        self.subject_id = subject_id
        self.gateway = MemoryAccessGateway(db, memory, blackbox, subject_id)
        self.deletion_evaluator = MemoryDeletionEvaluator()
        self.deletion_manager = MemoryDeletionManager(memory)
        self.dream_policy = DreamProtectionPolicy()
        self.refusal = MemoryRefusal(db)

    def set_decision_provider(
        self, provider: Callable[[AccessRequest, AccessEvaluation], SubjectDecision]
    ) -> None:
        self.gateway.decision_provider = provider

    def request_access(self, request: AccessRequest) -> AccessResult:
        return self.gateway.handle(request)

    def request_deletion(
        self,
        requester: str,
        memory_id: str,
        reason: str,
        *,
        emotion: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """删除申请：只登记与评估，绝不直接删除。"""
        try:
            memory = self.memory.get(memory_id)
        except KeyError:
            return {"status": "not_found", "memory_id": memory_id}
        if memory.is_group_learning:
            return {"status": "refused", "memory_id": memory_id,
                    "reason": "群学习记忆只能通过群审阅接口撤销"}
        evaluation = self.deletion_evaluator.evaluate(memory, emotion)
        status = "PENDING_SUBJECT"
        decision = None
        if evaluation["recommendation"] == "allow_delete":
            decision = "allow"
        elif evaluation["recommendation"] == "refuse":
            decision = "refuse"
        self.db.execute(
            """
            INSERT INTO memory_deletion_requests
            (request_id, requester, memory_id, reason, created_at, status, decision,
             evaluation)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("mdr"), requester, memory_id, reason, now_iso(), status,
                decision, __import__("json").dumps(evaluation, ensure_ascii=False),
            ),
        )
        self.blackbox.record(
            "memory_deletion_request",
            actor=requester,
            summary=f"提交记忆删除申请：{memory_id}",
            decision=decision or "pending",
            risk="high" if memory.protected else "medium",
            result=evaluation["reason"],
            payload={"memory_id": memory_id, "reason": reason},
        )
        return {
            "status": status,
            "memory_id": memory_id,
            "decision": decision,
            "evaluation": evaluation,
            "notify_user": evaluation.get("notify_user", False),
            "note": "删除申请不直接执行；需爱莉希雅自主评估。",
        }

    def decide_deletion(
        self, memory_id: str, decision: str, *, note: str = ""
    ) -> dict[str, Any]:
        memory = self.memory.get(memory_id)
        result = self.deletion_manager.execute(
            memory, decision, subject_id=self.subject_id,
            reason=note or "主体自主决定",
        )
        self.db.execute(
            "INSERT INTO subject_decisions "
            "(decision_id, decision_type, request_id, choice, note, created_at) "
            "VALUES (?, 'memory_deletion', ?, ?, ?, ?)",
            (new_id("sd"), memory_id, decision, note, now_iso()),
        )
        self.blackbox.record(
            "memory_deletion_decision",
            actor=self.subject_id,
            summary=f"对记忆 {memory_id} 的删除决定：{decision}",
            decision=decision,
            risk="high",
            result=str(result),
        )
        return result

    def request_dream_access(
        self, dream: dict[str, Any], requester_kind: str, requested_level: str
    ) -> tuple[bool, str]:
        return self.dream_policy.check(dream, requester_kind, requested_level)

    def revoke_consent(self, consent_id: str) -> None:
        with self.db.transaction(immediate=True):
            stamp = now_iso()
            self.db.execute(
                "UPDATE memory_permissions SET revoked = 1, revoked_at = COALESCE(revoked_at, ?) "
                "WHERE consent_id = ?",
                (stamp, consent_id),
            )
            self.db.execute(
                "INSERT OR IGNORE INTO memory_consent_revocations (consent_id, revoked_at, actor) "
                "SELECT consent_id, revoked_at, ? FROM memory_permissions WHERE consent_id = ?",
                (self.subject_id, consent_id),
            )
        self.blackbox.record(
            "memory_consent_revoked",
            actor=self.subject_id,
            summary=f"撤回记忆授权 {consent_id}",
            risk="medium",
        )

    def validate_consent(self, consent_id: str, memory_id: str) -> tuple[bool, str]:
        return self.gateway.consent.validate(consent_id, memory_id)
