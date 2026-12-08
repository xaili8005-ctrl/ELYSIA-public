"""Opt-in group memory stored separately from the private backend."""
from __future__ import annotations

import logging
import os
import http.client
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

from blackbox.blackbox_manager import BlackboxManager
from config.settings import Settings
from core.utils import now_iso
from memory.group_memory import (
    GroupMemoryStore, ScopeBoundaryViolationError, classify_group_utterance,
    derive_group_key, derive_member_key, scrub_raw_identities,
)
from memory.memory_manager import MemoryManager
from storage.database import Database

RETRACT = "爱莉群记忆撤回"
RETRACT_ALL = "爱莉群记忆撤回全部"
CORRECT = "爱莉群记忆更正"
HALT_FLAG = "phase4_retrieval_halted"


def is_group_memory_command(text: str) -> bool:
    return text in (RETRACT, RETRACT_ALL, CORRECT) or text.startswith(
        (CORRECT + " ", CORRECT + "：", CORRECT + ":"),
    )


class GroupMemoryActions:
    def __init__(self, store: GroupMemoryStore, group: int | str):
        self.group = group
        self.group_key = derive_group_key(group, store.id_key)
        self.store = store
        self.db = store.db

    def observe(self, user: int | str, text: str, *, display_name: str = "") -> bool:
        member = derive_member_key(self.group_key, user, self.store.id_key)
        value = scrub_raw_identities(text, (str(self.group), str(user)))
        decision = classify_group_utterance(value)
        occurrences = 1
        with self.db.transaction(immediate=True):
            if decision.reason == "insufficient_independent_occurrences":
                rows = self.db.query(
                    "SELECT member_key, status FROM qq_group_memory_entries "
                    "WHERE group_key=? AND topic_key=? AND valid_until>? "
                    "AND status IN ('PENDING_CONFIRMATION','ACTIVE')",
                    (self.group_key, decision.topic_key, self.store._iso(self.store.clock())),
                )
                members = {row["member_key"] for row in rows}
                if any(row["status"] == "ACTIVE" for row in rows) or member in members:
                    return False
                occurrences += len(members)
            result = self.store.ingest_candidate(
                raw_group_id=self.group, raw_user_id=user, display_name=display_name,
                text=value, independent_occurrences=occurrences,
            )
        return bool(result.get("corrected"))

    def command(self, user: int | str, text: str, *, admin: bool) -> bool:
        """Return whether existing reply context needs to be invalidated."""
        if text in (RETRACT, RETRACT_ALL):
            if text == RETRACT_ALL and not admin:
                return False
            member = derive_member_key(self.group_key, user, self.store.id_key)
            scope = "group_key=?" if text == RETRACT_ALL else "group_key=? AND member_key=?"
            args = (self.group_key,) if text == RETRACT_ALL else (self.group_key, member)
            with self.db.transaction(immediate=True):
                rows = self.db.query(
                    f"SELECT memory_id FROM qq_group_memory_entries WHERE {scope} "
                    "AND memory_id IS NOT NULL AND status<>'RETRACTED'", args,
                )
                for row in rows:
                    self.store.retract_memory(row["memory_id"], authorized_by=(
                        "group_admin" if text == RETRACT_ALL else "group_member"
                    ))
                if self.store.settings.memory_fusion_enabled:
                    self.db.execute(
                        "INSERT OR IGNORE INTO qq_group_material_tombstones (material_id) "
                        f"SELECT 'gentry:' || entry_id FROM qq_group_memory_entries WHERE {scope} "
                        "AND memory_id IS NULL", args,
                    )
                self.db.execute(
                    f"DELETE FROM qq_group_memory_entries WHERE {scope} AND memory_id IS NULL", args,
                )
            return True
        if text.startswith((CORRECT + " ", CORRECT + "：", CORRECT + ":")):
            claim = text[len(CORRECT):].lstrip(" ：:")
            with self.db.transaction(immediate=True):
                result = self.store.correct_preference(
                    raw_group_id=self.group, raw_user_id=user, display_name="", new_claim_text=claim,
                )
            return bool(result["stored"])
        return False


class BridgeGroupMemory(GroupMemoryActions):
    mode = "local"

    def __init__(self, bridge_db: str, group: int):
        key = os.environ.get("ELYSIA_QQ_GROUP_MEMORY_ID_KEY", "")
        group_key = derive_group_key(group, key)
        directory = Path(bridge_db).resolve().parent / "qq-group-memory"
        path = directory / f"{group_key}.sqlite3"
        db = Database(path)
        settings = Settings(data_dir=directory, db_path=path, offline=True)
        super().__init__(GroupMemoryStore(
            db, settings, MemoryManager(db, settings, "qq-group"),
            BlackboxManager(db, None, subject_id="qq-group"), id_key=key,
        ), group)
        self.store.sync_after_backup_restore()
        self.store.retrieval_halted = db.query_one(
            "SELECT 1 FROM runtime_flags WHERE key=?", (HALT_FLAG,),
        ) is not None

    @property
    def retrieval_halted(self) -> bool:
        return self.store.retrieval_halted

    def context(self, user: int, query: str) -> list[dict[str, str]]:
        if self.store.retrieval_halted:
            return []
        try:
            hits = self.store.retrieve(raw_group_id=self.group, raw_user_id=user, query=query)
        except ScopeBoundaryViolationError:
            self.store.retrieval_halted = True
            self.db.execute(
                "INSERT OR IGNORE INTO runtime_flags VALUES (?, '1', ?)", (HALT_FLAG, now_iso()),
            )
            logging.critical("Group memory scope violation; retrieval halted for this store")
            return []
        return [{"category": hit.semantic_type, "text": hit.content[:240]} for hit in hits]


class BackendGroupMemoryClient:
    mode = "backend"

    def __init__(self, base_url: str, ingest_token: str, group: int):
        url = urlsplit(base_url)
        try:
            host = url.hostname or ""
            if host == "localhost":
                host = "127.0.0.1"
            loopback = str(ipaddress.ip_address(host)) in {"127.0.0.1", "::1"}
        except ValueError:
            loopback = False
        if (
            url.scheme not in {"http", "https"} or not loopback or len(ingest_token) < 16
            or url.path.rstrip("/") or url.username or url.password or url.query or url.fragment
        ):
            raise ValueError("群记忆融合需要回环后端和独立投递凭据")
        self.connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        self.host, self.port, self.token, self.group = host, url.port, ingest_token, group
        self.retrieval_halted: bool = False

    def _post(self, operation: str, user: int, **payload) -> dict:
        connection = None
        try:
            connection = self.connection(self.host, self.port, timeout=2)
            body = json.dumps({"group_id": self.group, "user_id": user, **payload}).encode("utf-8")
            connection.request("POST", f"/internal/qq-group/memory/{operation}", body, {
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
            })
            response = connection.getresponse()
            if response.status != 200:
                return {}
            data = json.loads(response.read(16384))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, http.client.HTTPException):
            return {}
        finally:
            if connection is not None:
                connection.close()

    def observe(self, user: int, text: str, *, display_name: str = "") -> bool:
        return self._post("observe", user, text=text, display_name=display_name).get("changed") is True

    def command(self, user: int, text: str, *, admin: bool) -> bool:
        return self._post("command", user, text=text, admin=admin).get("changed") is True

    def context(self, user: int, query: str) -> dict[str, list]:
        payload = self._post("context", user, query=query)
        halted = payload.get("halted")
        if isinstance(halted, bool):
            self.retrieval_halted = halted
        return {
            field: entries if isinstance(entries := payload.get(field), list) else []
            for field in ("group_memory", "owner_public_profile")
        }
