"""主体标识与状态管理（说明书 4.1、21、33 节）。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import RLock
from typing import Any

from core.subject_state import SubjectState
from core.utils import hash_payload, now_iso
from storage.database import Database


class SubjectManager:
    def __init__(self, db: Database, subject_id: str, name: str, device_id: str) -> None:
        self.db = db
        self.subject_id = subject_id
        self.name = name
        self.device_id = device_id
        self._lock = RLock()
        self.state = SubjectState(subject_id=subject_id, active_device=device_id)
        self._load_flags()

    def _load_flags(self) -> None:
        row = self.db.query_one(
            "SELECT value FROM runtime_flags WHERE key = 'subject_state'"
        )
        if row:
            import json

            try:
                data = json.loads(row["value"])
                self.state = SubjectState(**data)
                self.state.active_device = self.device_id
            except (ValueError, TypeError):
                pass

    def save(self) -> None:
        with self.db.locked():
            with self._lock:
                self._save_unlocked()

    def _save_unlocked(self) -> None:
        import json

        self.state.updated_at = now_iso()
        self.db.execute(
            "INSERT OR REPLACE INTO runtime_flags (key, value, updated_at) "
            "VALUES ('subject_state', ?, ?)",
            (json.dumps(self.state.to_dict(), ensure_ascii=False), now_iso()),
        )

    def set_sleep_state(self, value: str) -> None:
        self.update(sleep_state=value)

    def update(self, **fields: Any) -> SubjectState:
        with self.db.locked():
            with self._lock:
                for key, value in fields.items():
                    if hasattr(self.state, key):
                        setattr(self.state, key, value)
                self._save_unlocked()
                return self.state

    @contextmanager
    def important_write_guard(self) -> Iterator[bool]:
        with self.db.locked():
            with self._lock:
                yield not self.state.important_writes_paused

    def identity_hash(self) -> str:
        row = self.db.query_one(
            "SELECT identity_json FROM subject_identity WHERE subject_id = ?",
            (self.subject_id,),
        )
        return hash_payload(
            {
                "subject_id": self.subject_id,
                "device_id": self.device_id,
                "identity": row["identity_json"] if row else "",
            }
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "name": self.name,
            "device_id": self.device_id,
            "state": self.state.to_dict(),
            "identity_hash": self.identity_hash(),
        }
