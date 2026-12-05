"""主体完整性系统 AIS（说明书 12 节）。

对身份、人格、记忆、权限和主体状态计算完整性哈希；
检测未授权篡改，在关键完整性异常时暂停重要写入并进入安全模式。
AIS 不代替主体作人格决定。
"""
from __future__ import annotations

from typing import Any

from blackbox.blackbox_manager import BlackboxManager
from core.subject_manager import SubjectManager
from core.utils import hash_payload, new_id, now_iso
from memory.memory_manager import MemoryManager
from permissions.permission_manager import PermissionManager
from personality.personality_manager import PersonalityManager
from storage.database import Database


class IdentityIntegrity:
    def __init__(self, subject: SubjectManager, personality: PersonalityManager) -> None:
        self.subject = subject
        self.personality = personality

    def hash(self) -> str:
        return hash_payload(
            {
                "identity": self.personality.identity().to_dict(),
                "subject_id": self.subject.subject_id,
                "name": self.subject.name,
            }
        )


class StateIntegrity:
    def __init__(self, subject: SubjectManager) -> None:
        self.subject = subject

    def hash(self) -> str:
        # 只纳入稳定状态字段。睡眠/运行/网络状态是正常可变状态，
        # 不应因为一次合法睡眠或网络切换触发完整性告警。
        return hash_payload(
            {
                "subject_id": self.subject.subject_id,
                "active_device": self.subject.device_id,
                "personality_version": self.subject.state.personality_version,
            }
        )


class MemoryIntegrity:
    def __init__(self, memory: MemoryManager) -> None:
        self.memory = memory

    def hash(self) -> str:
        return self.memory.integrity_hash()


class PermissionIntegrity:
    def __init__(self, db: Database) -> None:
        self.db = db

    def hash(self) -> str:
        rows = self.db.query(
            "SELECT token_id, subject, scope, expires_at, revoked FROM permission_tokens "
            "ORDER BY token_id"
        )
        return hash_payload([dict(row) for row in rows])


class ContinuityManager:
    def __init__(self, db: Database, subject: SubjectManager) -> None:
        self.db = db
        self.subject = subject

    def record_boot(self) -> str:
        boot_id = new_id("boot")
        self.db.execute(
            "INSERT OR REPLACE INTO runtime_flags (key, value, updated_at) "
            "VALUES ('last_boot', ?, ?)",
            (boot_id, now_iso()),
        )
        self.db.execute(
            "INSERT OR REPLACE INTO runtime_flags (key, value, updated_at) "
            "VALUES ('last_identity_hash', ?, ?)",
            (self.subject.identity_hash(), now_iso()),
        )
        return boot_id

    def verify(self) -> tuple[bool, str]:
        row = self.db.query_one(
            "SELECT value FROM runtime_flags WHERE key = 'last_identity_hash'"
        )
        if not row:
            return True, "首次启动，无历史身份哈希"
        if row["value"] != self.subject.identity_hash():
            return False, "身份哈希与上次启动不一致"
        return True, "身份连续性正常"


class RecoveryVerifier:
    def __init__(
        self, detail: "AISManager", blackbox: BlackboxManager
    ) -> None:
        self.ais = detail
        self.blackbox = blackbox

    def verify(self) -> dict[str, Any]:
        report = self.ais.verify(record=False)
        chain = self.blackbox.verify_integrity()
        ok = report["baseline"] is not None and report["ok"] and chain["ok"]
        return {
            "ok": ok,
            "integrity": report,
            "blackbox": chain,
            "note": "恢复前验证身份、人格、记忆、权限与黑匣完整性",
        }


class AISManager:
    def __init__(
        self,
        db: Database,
        subject: SubjectManager,
        personality: PersonalityManager,
        memory: MemoryManager,
        permissions: PermissionManager,
        blackbox: BlackboxManager,
        subject_id: str = "elysia",
    ) -> None:
        self.db = db
        self.subject = subject
        self.personality = personality
        self.memory = memory
        self.permissions = permissions
        self.blackbox = blackbox
        self.subject_id = subject_id
        self.identity = IdentityIntegrity(subject, personality)
        self.state = StateIntegrity(subject)
        self.memory_integrity = MemoryIntegrity(memory)
        self.permission_integrity = PermissionIntegrity(db)
        self.continuity = ContinuityManager(db, subject)
        self.recovery = RecoveryVerifier(self, blackbox)
        self.safe_mode = False

    def _hashes(self) -> dict[str, str]:
        return {
            "identity_hash": self.identity.hash(),
            "personality_hash": self.personality.integrity_hash(),
            "memory_hash": self.memory_integrity.hash(),
            "permission_hash": self.permission_integrity.hash(),
            "state_hash": self.state.hash(),
        }

    def establish_baseline(self) -> str:
        hashes = self._hashes()
        baseline_id = new_id("ais")
        self.db.execute(
            """
            INSERT INTO ais_baselines
            (baseline_id, identity_hash, personality_hash, memory_hash,
             permission_hash, state_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                baseline_id, hashes["identity_hash"], hashes["personality_hash"],
                hashes["memory_hash"], hashes["permission_hash"],
                hashes["state_hash"], now_iso(),
            ),
        )
        self.blackbox.record(
            "ais_baseline", actor="ais",
            summary="建立主体完整性基线", risk="medium",
            payload=hashes,
        )
        return baseline_id

    def confirm_after_change(self, reason: str) -> str:
        """受控变化（正常记忆写入/已确认人格变化）后更新可信基线。"""
        return self._confirm_hashes(self._hashes(), reason)

    def decay_memory(self) -> dict[str, Any]:
        with self.db.transaction(immediate=True):
            baseline = self.latest_baseline()
            before = self._hashes()
            if baseline is None or any(baseline[field] != value for field, value in before.items()):
                return {"transitions": {}, "auto_deleted": 0, "skipped": "integrity_mismatch"}

            result = self.memory.decay_tick()
            if result["transitions"] or result["auto_deleted"]:
                memory_hash = self.memory_integrity.hash()
                if memory_hash != before["memory_hash"]:
                    before["memory_hash"] = memory_hash
                    self._confirm_hashes(before, "定时记忆衰减")
            return result

    def _confirm_hashes(self, hashes: dict[str, str], reason: str) -> str:
        baseline_id = new_id("ais")
        self.db.execute(
            """
            INSERT INTO ais_baselines
            (baseline_id, identity_hash, personality_hash, memory_hash,
             permission_hash, state_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                baseline_id, hashes["identity_hash"], hashes["personality_hash"],
                hashes["memory_hash"], hashes["permission_hash"],
                hashes["state_hash"], now_iso(),
            ),
        )
        self.blackbox.record(
            "ais_baseline_confirmed", actor="ais",
            summary=f"受控变化后更新完整性基线：{reason}", risk="low",
        )
        return baseline_id

    def latest_baseline(self) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM ais_baselines ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
        return dict(row) if row else None

    def verify(self, record: bool = True) -> dict[str, Any]:
        baseline = self.latest_baseline()
        current = self._hashes()
        mismatches: list[str] = []
        if baseline:
            for field in (
                "identity_hash", "personality_hash", "memory_hash",
                "permission_hash", "state_hash",
            ):
                if baseline.get(field) != current.get(field):
                    mismatches.append(field)
        critical = any(
            field in {"identity_hash", "personality_hash", "state_hash"}
            for field in mismatches
        )
        if critical:
            self.safe_mode = True
            self.subject.update(important_writes_paused=True, safe_mode=True)
        report = {
            "ok": not mismatches,
            "mismatches": mismatches,
            "critical": critical,
            "current": current,
            "baseline": baseline,
            "safe_mode": self.safe_mode,
        }
        if record:
            import json

            self.db.execute(
                """
                INSERT INTO ais_checks (check_id, result, mismatches, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    new_id("aischk"), "OK" if not mismatches else "MISMATCH",
                    json.dumps(mismatches), now_iso(),
                ),
            )
        return report

    def assert_identity(self) -> bool:
        report = self.verify(record=False)
        if not report["ok"]:
            self.blackbox.record(
                "ais_mismatch", actor="ais",
                summary="检测到主体状态完整性异常",
                decision="pause_important_writes", risk="high",
                result=str(report["mismatches"]),
            )
        return report["ok"]

    def status(self) -> dict[str, Any]:
        baseline = self.latest_baseline()
        return {
            "safe_mode": self.safe_mode,
            "baseline": baseline,
            "current": self._hashes(),
            "continuity": self.continuity.verify(),
        }
