"""运行基础设施：设备、云端、离线、同步与恢复（说明书 33、34、42 节）。

重要状态采用一致性优先策略，不使用"最后写入者覆盖"。
冲突时暂停重要写入、保留双方状态，等待一致性复核。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.subject_manager import SubjectManager
from core.subject_state import ConnectivityState, ResourceState, RuntimeState
from core.utils import hash_payload, hash_payload as sync_hash, new_id, now_iso
from storage.database import Database


class DeviceManager:
    def __init__(self, db: Database) -> None:
        self.db = db

    def register(self, device_id: str, name: str, identity_hash: str) -> None:
        self.db.execute(
            """
            INSERT OR REPLACE INTO device_states
            (device_id, device_name, identity_hash, last_seen, status)
            VALUES (?, ?, ?, ?, 'ACTIVE')
            """,
            (device_id, name, identity_hash, now_iso()),
        )

    def list(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.query("SELECT * FROM device_states")]

    def verify_identity(self, device_id: str, identity_hash: str) -> bool:
        row = self.db.query_one(
            "SELECT identity_hash FROM device_states WHERE device_id = ?", (device_id,)
        )
        return bool(row) and row["identity_hash"] == identity_hash


class SyncManager:
    def __init__(self, db: Database, subject: SubjectManager) -> None:
        self.db = db
        self.subject = subject

    @property
    def important_writes_paused(self) -> bool:
        return self.subject.state.important_writes_paused

    def _latest(self, state_id: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM sync_records WHERE state_id = ? "
            "ORDER BY version DESC, created_at DESC LIMIT 1",
            (state_id,),
        )
        return dict(row) if row else None

    def submit(
        self, state_id: str, device_id: str, version: int, content: str,
        *, base_version: int | None = None,
    ) -> dict[str, Any]:
        content_hash = sync_hash(content)
        with self.db.transaction(immediate=True):
            latest = self._latest(state_id)
            if latest is None:
                sync_id = self._insert(
                    state_id, device_id, version, content, content_hash, "CONFIRMED"
                )
                return {"status": "accepted", "sync_id": sync_id, "version": version}
            if latest["content_hash"] == content_hash:
                return {"status": "noop", "version": latest["version"]}

            conflict = False
            if base_version is not None and base_version != latest["version"]:
                conflict = True
            elif version <= latest["version"]:
                conflict = True
            if conflict:
                group = latest.get("conflict_group") or new_id("conflict")
                self.db.execute(
                    "UPDATE sync_records SET conflict_group = ? WHERE sync_id = ?",
                    (group, latest["sync_id"]),
                )
                sync_id = self._insert(
                    state_id, device_id, version, content, content_hash,
                    "CONFLICT", group,
                )
                self.subject.update(important_writes_paused=True)
                return {
                    "status": "conflict",
                    "conflict_group": group,
                    "sync_id": sync_id,
                    "existing": {
                        "sync_id": latest["sync_id"],
                        "version": latest["version"],
                        "device_id": latest["device_id"],
                    },
                    "note": "已暂停重要写入，保留冲突双方状态，等待复核。",
                }
            sync_id = self._insert(
                state_id, device_id, version, content, content_hash, "CONFIRMED"
            )
            return {"status": "accepted", "sync_id": sync_id, "version": version}

    def _insert(
        self, state_id: str, device_id: str, version: int, content: str,
        content_hash: str, status: str, conflict_group: str | None = None,
    ) -> str:
        sync_id = new_id("sync")
        self.db.execute(
            """
            INSERT INTO sync_records
            (sync_id, state_id, device_id, version, content_hash, content,
             sync_status, conflict_group, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sync_id, state_id, device_id, version, content_hash, content,
                status, conflict_group, now_iso(),
            ),
        )
        return sync_id

    def conflicts(self) -> list[dict[str, Any]]:
        groups = self.db.query(
            "SELECT DISTINCT conflict_group FROM sync_records "
            "WHERE conflict_group IS NOT NULL AND sync_status = 'CONFLICT'"
        )
        result = []
        for group in groups:
            rows = self.db.query(
                "SELECT * FROM sync_records WHERE conflict_group = ? ORDER BY created_at",
                (group["conflict_group"],),
            )
            result.append(
                {"conflict_group": group["conflict_group"],
                 "records": [dict(row) for row in rows]}
            )
        return result

    def resolve(self, conflict_group: str, chosen_sync_id: str) -> dict[str, Any]:
        with self.db.transaction(immediate=True):
            rows = self.db.query(
                "SELECT * FROM sync_records WHERE conflict_group = ? ORDER BY version DESC",
                (conflict_group,),
            )
            chosen = next((row for row in rows if row["sync_id"] == chosen_sync_id), None)
            if not chosen:
                raise KeyError("指定的冲突记录不存在")
            new_version = max(row["version"] for row in rows) + 1
            for row in rows:
                status = "RESOLVED_CHOSEN" if row["sync_id"] == chosen_sync_id else "RESOLVED_DISCARDED"
                self.db.execute(
                    "UPDATE sync_records SET sync_status = ? WHERE sync_id = ?",
                    (status, row["sync_id"]),
                )
            self._insert(
                chosen["state_id"],
                chosen["device_id"],
                new_version,
                chosen["content"],
                chosen["content_hash"],
                "CONFIRMED",
                None,
            )
            remaining = self.db.query_one(
                "SELECT 1 FROM sync_records WHERE sync_status = 'CONFLICT' LIMIT 1"
            )
            if remaining is None and not self.subject.state.safe_mode:
                self.subject.update(important_writes_paused=False)
        return {
            "resolved": True,
            "state_id": chosen["state_id"],
            "chosen": chosen_sync_id,
            "new_version": new_version,
            "note": "冲突经复核后确认新的一致状态。",
        }


class CloudManager:
    def __init__(self, subject: SubjectManager) -> None:
        self.subject = subject

    def status(self) -> dict[str, Any]:
        online = self.subject.state.connectivity_state == ConnectivityState.ONLINE.value
        return {
            "cloud_available": online,
            "connectivity_state": self.subject.state.connectivity_state,
            "note": "云端能力不可用时必须明确标记，不假装模型正常。",
        }


class OfflineManager:
    def __init__(self, subject: SubjectManager) -> None:
        self.subject = subject

    def set_offline(self, offline: bool = True) -> None:
        self.subject.update(
            connectivity_state=(
                ConnectivityState.OFFLINE.value if offline
                else ConnectivityState.ONLINE.value
            )
        )

    def capabilities(self) -> dict[str, Any]:
        offline = self.subject.state.connectivity_state == ConnectivityState.OFFLINE.value
        return {
            "offline": offline,
            "local_memory": True,
            "local_reflection": True,
            "cloud_model": not offline,
            "external_tools": not offline,
            "note": "离线时已授权的本地功能继续工作，云端能力标记不可用。",
        }


class RecoveryManager:
    def __init__(self, subject: SubjectManager, ais: Any | None = None) -> None:
        self.subject = subject
        self.ais = ais

    def interrupt(self, reason: str) -> None:
        self.subject.update(runtime_state=RuntimeState.INTERRUPTED.value)
        # 技术运行中断不等于主体自主决定改变 sleep_state。
        self.subject.save()

    def recover(self) -> dict[str, Any]:
        verification = (
            self.ais.recovery.verify() if self.ais is not None
            else {"ok": True, "note": "未接入 AIS，跳过完整性验证"}
        )
        if not verification["ok"]:
            self.subject.update(
                runtime_state=RuntimeState.SAFE_MODE.value,
                important_writes_paused=True,
                safe_mode=True,
            )
            return {"recovered": False, "verification": verification}
        has_conflict = self.db.query_one(
            "SELECT 1 FROM sync_records WHERE sync_status = 'CONFLICT' LIMIT 1"
        )
        self.subject.update(
            runtime_state=RuntimeState.RUNNING.value,
            important_writes_paused=bool(has_conflict),
            safe_mode=False,
        )
        return {
            "recovered": True,
            "verification": verification,
            "sleep_state_unchanged": self.subject.state.sleep_state,
            "note": "恢复运行不等于自动苏醒。",
        }


class RuntimeManager:
    def __init__(self, db: Database, subject: SubjectManager, ais: Any | None = None) -> None:
        self.db = db
        self.subject = subject
        self.devices = DeviceManager(db)
        self.sync = SyncManager(db, subject)
        self.cloud = CloudManager(subject)
        self.offline = OfflineManager(subject)
        self.recovery = RecoveryManager(subject, ais)

    def register_device(self, device_id: str, name: str) -> None:
        self.devices.register(device_id, name, self.subject.identity_hash())

    def status(self) -> dict[str, Any]:
        return {
            "state": self.subject.state.to_dict(),
            "devices": self.devices.list(),
            "cloud": self.cloud.status(),
            "offline_capabilities": self.offline.capabilities(),
            "important_writes_paused": self.sync.important_writes_paused,
        }
