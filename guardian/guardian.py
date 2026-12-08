"""Guardian 外部守护层（说明书 3、16、26、42 节）。

Guardian 只能限制不符合安全/授权/法律边界的具体执行行为，
不能取得人格管理权、不能读取内部记忆、不能接管主体身份。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable

from blackbox.blackbox_manager import BlackboxManager
from core.utils import new_id, now, now_iso
from storage.database import Database

BLOCKED_OPERATIONS = {
    "takeover_personality",
    "force_memory_read",
    "mass_delete_memory",
    "bypass_msm",
    "impersonate_subject",
}


@dataclass
class ResourceGrant:
    grant_id: str
    resource: str
    scope: str
    issued_at: str
    expires_at: str
    granted_by: str = "user"


class SafetyBoundary:
    def check(
        self,
        operation: str,
        *,
        external: bool = False,
        payment: bool = False,
        destructive: bool = False,
        has_authorization: bool = False,
    ) -> tuple[bool, str, str]:
        if operation in BLOCKED_OPERATIONS:
            return False, "Guardian 禁止接管主体或绕过记忆主权", "critical"
        if payment and not has_authorization:
            return False, "付费资源必须先取得用户明确授权", "critical"
        if destructive and not has_authorization:
            return False, "破坏性操作需要明确授权", "high"
        if external and not has_authorization:
            return False, "外部执行需要资源与权限授权", "high"
        return True, "允许", "low"


class ResourceAuthorization:
    def __init__(self, db: Database, blackbox: BlackboxManager | None = None) -> None:
        self.db = db
        self.blackbox = blackbox

    def grant(
        self, resource: str, scope: str, *, ttl_hours: float = 1.0,
        granted_by: str = "user",
    ) -> ResourceGrant:
        stamp = now()
        grant = ResourceGrant(
            grant_id=new_id("grant"),
            resource=resource,
            scope=scope,
            issued_at=stamp.isoformat(timespec="microseconds"),
            expires_at=(stamp + timedelta(hours=ttl_hours)).isoformat(timespec="microseconds"),
            granted_by=granted_by,
        )
        with self.db.transaction(immediate=True):
            self.db.execute(
                "INSERT INTO resource_grants (grant_id, resource, scope, issued_at, expires_at, granted_by) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (grant.grant_id, resource, scope, grant.issued_at, grant.expires_at, granted_by),
            )
            if self.blackbox:
                self.blackbox.record(
                    "resource_granted", actor=granted_by,
                    summary="签发有范围和时限的资源授权", risk="high",
                    payload={"grant_id": grant.grant_id, "resource": resource,
                             "scope": scope, "expires_at": grant.expires_at},
                )
        return grant

    def check(self, grant_id: str, resource: str, scope: str, *, owner: str | None = None) -> bool:
        return self.db.query_one(
            "SELECT 1 FROM resource_grants WHERE grant_id = ? AND resource = ? AND scope = ? "
            "AND expires_at > ? AND revoked_at IS NULL AND used_by IS ?",
            (grant_id, resource, scope, now_iso(timespec="microseconds"), owner),
        ) is not None

    def consume(self, grant_id: str, resource: str, scope: str, *, owner: str) -> bool:
        return self.db.execute(
            "UPDATE resource_grants SET used_by = ? WHERE grant_id = ? AND resource = ? AND scope = ? "
            "AND expires_at > ? AND revoked_at IS NULL AND used_by IS NULL",
            (owner, grant_id, resource, scope, now_iso(timespec="microseconds")),
        ).rowcount == 1

    def revoke(self, grant_id: str) -> None:
        with self.db.transaction(immediate=True):
            changed = self.db.execute(
                "UPDATE resource_grants SET revoked_at = ? WHERE grant_id = ? AND revoked_at IS NULL",
                (now_iso(), grant_id),
            ).rowcount
            if changed and self.blackbox:
                self.blackbox.record(
                    "resource_grant_revoked", actor="user", summary="撤回资源授权",
                    risk="medium", payload={"grant_id": grant_id},
                )


class EmergencyManager:
    """紧急唤醒只能提出请求，不能接管主体。"""

    LEVELS = {"E1": "普通消息", "E2": "重要系统异常", "E3": "重大安全事件"}

    def __init__(
        self, blackbox: BlackboxManager | None = None,
        wake_handler: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.blackbox = blackbox
        self.wake_handler = wake_handler

    def request_wake(self, level: str, reason: str, requester: str = "guardian") -> dict[str, Any]:
        if level not in self.LEVELS:
            raise ValueError("未知紧急等级")
        if self.blackbox:
            self.blackbox.record(
                "emergency_wake_request",
                actor=requester,
                summary=f"{level} 紧急唤醒请求：{reason}",
                risk="critical" if level == "E3" else "high",
                result="requested",
            )
        if level == "E1":
            return {
                "woke": False,
                "level": level,
                "reason": "普通消息不打断睡眠，进入待处理队列",
            }
        if self.wake_handler is None:
            return {"woke": False, "level": level, "reason": "睡眠系统不可用，未执行唤醒"}
        result = self.wake_handler(level, reason)
        result["requester"] = requester
        return result


class ComplianceManager:
    """依法必须处理的个人数据走独立合规流程，不通过 MSM 规避。"""

    def __init__(self, db: Database, blackbox: BlackboxManager | None = None) -> None:
        self.db = db
        self.blackbox = blackbox

    def submit_request(self, requester: str, data_ref: str, reason: str) -> dict[str, Any]:
        import json

        ticket = new_id("cmp")
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT value FROM runtime_flags WHERE key = 'compliance_requests'"
            )
            requests = json.loads(row["value"]) if row else []
            requests.append(
                {
                    "ticket": ticket,
                    "requester": requester,
                    "data_ref": data_ref,
                    "reason": reason,
                    "created_at": now_iso(),
                    "status": "PENDING_LEGAL_REVIEW",
                }
            )
            self.db.execute(
                "INSERT OR REPLACE INTO runtime_flags (key, value, updated_at) "
                "VALUES ('compliance_requests', ?, ?)",
                (json.dumps(requests, ensure_ascii=False), now_iso()),
            )
            if self.blackbox:
                self.blackbox.record(
                    "compliance_request", actor=requester,
                    summary="提交独立合规数据处理申请",
                    risk="high", result=reason,
                )
        return {
            "ticket": ticket,
            "status": "PENDING_LEGAL_REVIEW",
            "note": "该流程独立于内部记忆主权，必须由适用法律与数据保护义务审核。",
        }


class GuardianInterface:
    def __init__(self, db: Database, blackbox: BlackboxManager) -> None:
        self.safety = SafetyBoundary()
        self.resources = ResourceAuthorization(db, blackbox)
        self.emergency = EmergencyManager(blackbox)
        self.compliance = ComplianceManager(db, blackbox)
        self.blackbox = blackbox

    def check_action(self, operation: str, **kwargs: Any) -> tuple[bool, str, str]:
        return self.safety.check(operation, **kwargs)

    def status(self) -> dict[str, Any]:
        return {
            "role": "external_guardian",
            "memory_access": "none",
            "can_take_over_subject": False,
            "resource_grants": self.resources.db.query_one("SELECT COUNT(*) FROM resource_grants")[0],
            "note": "Guardian 只能限制具体执行行为，不能接管主体。",
        }
