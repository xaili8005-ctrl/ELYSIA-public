"""权限、令牌与 ETLT（说明书 16、17 节）。

- 令牌具有权限范围、有效期限、使用次数与撤销状态；
- 读取权限不自动包含修改权限；
- ETLT 紧急令牌必须有明确期限，不能成为永久权限；
- ETLT 不能绕过 Guardian、必要审核和 AI 权限边界；
- 所有签发、使用、撤销与过期均应审计。
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from core.utils import now, now_iso, parse_iso
from blackbox.blackbox_manager import BlackboxManager
from storage.database import Database

MAX_ETLT_TTL_SECONDS = 3600


class PermissionDenied(PermissionError):
    pass


@dataclass(slots=True)
class Token:
    token_id: str
    subject: str
    scope: str
    level: str | None
    issued_at: str
    expires_at: str
    max_uses: int
    uses: int
    revoked: bool
    emergency: bool
    reason: str

    @property
    def expired(self) -> bool:
        return now() >= parse_iso(self.expires_at)

    @property
    def active(self) -> bool:
        return not self.revoked and not self.expired and self.uses < self.max_uses

    def as_dict(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "subject": self.subject,
            "scope": self.scope,
            "level": self.level,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "max_uses": self.max_uses,
            "uses": self.uses,
            "revoked": self.revoked,
            "emergency": self.emergency,
            "reason": self.reason,
            "active": self.active,
        }


class PermissionManager:
    def __init__(self, db: Database, blackbox: BlackboxManager | None = None) -> None:
        self.db = db
        self.blackbox = blackbox

    def issue(
        self,
        subject: str,
        scope: str,
        *,
        ttl_seconds: int = 3600,
        level: str | None = None,
        max_uses: int = 1,
        emergency: bool = False,
        reason: str = "",
    ) -> Token:
        if ttl_seconds <= 0:
            raise ValueError("令牌必须有正的有效期限")
        if emergency and ttl_seconds > MAX_ETLT_TTL_SECONDS:
            raise ValueError("ETLT 紧急令牌期限不得超过 1 小时")
        token_id = f"tok_{secrets.token_urlsafe(18)}"
        issued = now()
        expires = issued + timedelta(seconds=ttl_seconds)
        self.db.execute(
            """
            INSERT INTO permission_tokens
            (token_id, subject, scope, level, issued_at, expires_at, max_uses,
             uses, revoked, emergency, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
            """,
            (
                token_id, subject, scope, level, issued.isoformat(timespec="seconds"),
                expires.isoformat(timespec="seconds"), max_uses,
                1 if emergency else 0, reason, now_iso(),
            ),
        )
        if self.blackbox:
            self.blackbox.record(
                "token_issued" if not emergency else "etlt_issued",
                actor=subject,
                summary=f"签发{'紧急' if emergency else ''}令牌 {token_id}",
                risk="high" if emergency else "medium",
                payload={
                    "scope": scope,
                    "level": level,
                    "ttl_seconds": ttl_seconds,
                    "max_uses": max_uses,
                    "reason": reason,
                },
            )
        return self.get(token_id)

    def get(self, token_id: str) -> Token:
        row = self.db.query_one(
            "SELECT * FROM permission_tokens WHERE token_id = ?", (token_id,)
        )
        if not row:
            raise PermissionDenied("令牌不存在")
        return Token(
            token_id=row["token_id"],
            subject=row["subject"],
            scope=row["scope"],
            level=row["level"],
            issued_at=row["issued_at"],
            expires_at=row["expires_at"],
            max_uses=row["max_uses"],
            uses=row["uses"],
            revoked=bool(row["revoked"]),
            emergency=bool(row["emergency"]),
            reason=row["reason"] or "",
        )

    def validate(
        self,
        token_id: str,
        required_scope: str | None = None,
        *,
        consume: bool = False,
    ) -> tuple[bool, str, Token | None]:
        if not consume:
            try:
                token = self.get(token_id)
            except PermissionDenied as exc:
                return False, str(exc), None
            reason = self._validation_error(token, required_scope)
            return (False, reason, token) if reason else (True, "ok", token)

        with self.db.transaction(immediate=True):
            try:
                token = self.get(token_id)
            except PermissionDenied as exc:
                return False, str(exc), None
            reason = self._validation_error(token, required_scope)
            if reason:
                return False, reason, token
            cursor = self.db.execute(
                "UPDATE permission_tokens SET uses = uses + 1 "
                "WHERE token_id = ? AND revoked = 0 AND uses < max_uses",
                (token_id,),
            )
            if cursor.rowcount != 1:
                return False, "令牌状态已变化，请重试", self.get(token_id)
            token.uses += 1
        if self.blackbox:
            self.blackbox.record(
                "token_used",
                actor=token.subject,
                summary=f"使用令牌 {token_id} 访问 {required_scope or token.scope}",
                risk="high" if token.emergency else "low",
            )
        return True, "ok", token

    def _validation_error(self, token: Token, required_scope: str | None) -> str:
        if token.revoked:
            return "令牌已撤销"
        if token.expired:
            return "令牌已过期"
        if token.uses >= token.max_uses:
            return "令牌使用次数已耗尽"
        if required_scope and not self._scope_allows(token.scope, required_scope):
            return f"令牌范围不覆盖 {required_scope}"
        return ""

    @staticmethod
    def _scope_allows(granted: str, required: str) -> bool:
        if granted in {"*", required}:
            return True
        if granted.endswith(":*"):
            return required.startswith(granted[:-1])
        return False

    def revoke(self, token_id: str, reason: str = "") -> None:
        self.db.execute(
            "UPDATE permission_tokens SET revoked = 1 WHERE token_id = ?",
            (token_id,),
        )
        if self.blackbox:
            self.blackbox.record(
                "token_revoked",
                actor="permission_manager",
                summary=f"撤销令牌 {token_id}",
                risk="medium",
                result=reason,
            )

    def expire_due(self) -> int:
        rows = self.db.query(
            "SELECT token_id FROM permission_tokens WHERE revoked = 0 AND expires_at <= ?",
            (now_iso(),),
        )
        for row in rows:
            self.revoke(row["token_id"], "到期自动失效")
        return len(rows)

    def list_tokens(self, subject: str | None = None) -> list[dict]:
        if subject:
            rows = self.db.query(
                "SELECT * FROM permission_tokens WHERE subject = ? ORDER BY issued_at DESC",
                (subject,),
            )
        else:
            rows = self.db.query(
                "SELECT * FROM permission_tokens ORDER BY issued_at DESC LIMIT 100"
            )
        return [dict(row) for row in rows]


class ETLTManager:
    """紧急时限临时令牌。"""

    def __init__(self, permissions: PermissionManager) -> None:
        self.permissions = permissions

    def issue(
        self,
        subject: str,
        scope: str,
        *,
        ttl_seconds: int = 900,
        reason: str,
        guardian_ack: bool = False,
    ) -> Token:
        if not guardian_ack:
            raise PermissionDenied("ETLT 签发需要 Guardian 知悉与安全边界确认")
        if not reason.strip():
            raise ValueError("ETLT 必须说明紧急事件依据")
        normalized = scope.strip().lower()
        if (
            normalized in {"*", "memory:all"}
            or "*" in normalized
            or any(word in normalized for word in ("delete", "write", "modify", "update"))
        ):
            raise PermissionDenied("ETLT 不得获得无限制记忆、记忆修改或删除权限")
        return self.permissions.issue(
            subject,
            scope,
            ttl_seconds=min(ttl_seconds, MAX_ETLT_TTL_SECONDS),
            level="A3",
            max_uses=1,
            emergency=True,
            reason=reason,
        )

    def revoke(self, token_id: str, reason: str = "紧急事件解除") -> None:
        self.permissions.revoke(token_id, reason)


class CrossAIAccessPolicy:
    """跨 AI 记忆访问的三级权限约束（具体等级映射由 MSM 统一执行）。

    这里只负责签发带范围与期限的令牌，不直接访问任何记忆。
    """

    LEVELS = {"summary": "A1", "selected": "A2", "limited_time": "A3"}

    def __init__(self, permissions: PermissionManager) -> None:
        self.permissions = permissions

    def issue(
        self,
        ai_identity: str,
        access_level: str,
        *,
        ttl_seconds: int = 1800,
        reason: str,
    ) -> Token:
        if access_level not in self.LEVELS:
            raise ValueError("未知的跨 AI 访问等级")
        return self.permissions.issue(
            ai_identity,
            f"memory:{access_level}",
            ttl_seconds=ttl_seconds,
            level=self.LEVELS[access_level],
            max_uses=1,
            reason=reason,
        )


class ExpirationManager:
    def __init__(self, permissions: PermissionManager) -> None:
        self.permissions = permissions

    def sweep(self) -> int:
        return self.permissions.expire_due()


class RevocationManager:
    def __init__(self, permissions: PermissionManager) -> None:
        self.permissions = permissions

    def revoke(self, token_id: str, reason: str = "") -> None:
        self.permissions.revoke(token_id, reason)
