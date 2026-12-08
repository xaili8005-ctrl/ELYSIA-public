"""Scope-first retrieval and owner-only alignment for memory fusion."""
from __future__ import annotations

import hmac
import re

from core.utils import now_iso
from memory.group_memory import (
    GroupMemoryError, GroupMemoryHit, ScopeBoundaryViolationError, classify_group_utterance,
    derive_group_key, derive_member_key, derive_person_key,
)
from memory.memory_types import RetrievedMemory
from memory.public_safe_profile import is_public_safe_eligible, replay_public_safe_tombstones


_GROUP_ROWS = """
    SELECT e.*, m.content, m.summary, m.source_type, m.importance,
           m.stability_multiplier, m.lifecycle, m.tags, m.created_at AS mem_created_at
    FROM qq_group_memory_entries e JOIN memories m ON m.id=e.memory_id
    WHERE e.status='ACTIVE' AND m.lifecycle='ACTIVE'
      AND (e.valid_until IS NULL OR julianday(e.valid_until)>julianday(?))
      AND (e.semantic_type<>'EXPLICIT_COMMITMENT' OR (
          e.commitment_status='ACTIVE' AND (e.due_at IS NULL OR julianday(e.due_at)>julianday(?))))
      AND m.source_ref='qq_group:' || e.group_key || ':' || e.member_key
      AND EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value='scope:group_learning')
      AND EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value='scope:qq_group:' || e.group_key)
      AND EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value='scope:qq_member:' || e.member_key)
      AND NOT EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value='context:retracted')
      AND NOT EXISTS (SELECT 1 FROM qq_group_material_tombstones t WHERE t.memory_id=e.memory_id)
"""
_GROUP_VISIBILITY = " AND e.group_key=? AND (e.disclosure_scope='group' OR e.member_key=?)"
_FLAG_PREFIX = "memory_fusion_halted:"


class MemoryFusionCoordinator:
    def __init__(self, settings, db, memory, group_store, profiles, blackbox) -> None:
        self.settings = settings
        self.db = db
        self.memory = memory
        self.group_store = group_store
        self.profiles = profiles
        self.blackbox = blackbox

    @property
    def owner_key(self) -> str:
        key = self.settings.qq_owner_person_key
        return key if re.fullmatch(r"[0-9a-f]{32}", key) else ""

    @property
    def owner_tag(self) -> str:
        return f"context:owner_turn:{self.owner_key}"

    def is_owner_private(self, conversation_id: str) -> bool:
        if not self.settings.memory_fusion_enabled or not self.owner_key:
            return False
        if conversation_id == "default":
            return True
        if not conversation_id.startswith("qq:private:"):
            return False
        try:
            key = derive_person_key(conversation_id.removeprefix("qq:private:"), self.group_store.id_key)
        except GroupMemoryError:
            return False
        return hmac.compare_digest(key, self.owner_key)

    def sync_after_backup_restore(self) -> None:
        self.group_store.sync_after_backup_restore()
        with self.db.transaction(immediate=True) as connection:
            replay_public_safe_tombstones(connection)

    def _group_rows(self, condition: str, *params) -> list[dict]:
        stamp = self.group_store._iso(self.group_store.clock())
        return [dict(row) for row in self.db.query(_GROUP_ROWS + condition, (stamp, stamp, *params))]

    def retrieve_private_group(self, query: str, conversation_id: str, *,
                               observation: dict | None = None) -> list[GroupMemoryHit]:
        if not self.is_owner_private(conversation_id):
            if observation is not None:
                observation["authorization"]["group_candidate_count"] = 0
            return []
        rows = self._group_rows(
            " AND (e.disclosure_scope='group' OR (e.is_owner=1 AND e.person_key=?)) "
            "AND NOT EXISTS (SELECT 1 FROM runtime_flags WHERE key=? || e.group_key)",
            self.owner_key, _FLAG_PREFIX,
        )
        if observation is not None:
            observation["authorization"]["group_candidate_count"] = len(rows)
        return self.group_store.rank_rows(rows, query, limit=4, min_relevance=0.30)

    def retrieve_for_private(
        self, query: str, conversation_id: str, *, limit: int | None = None, observation: dict | None = None,
    ) -> tuple[list[RetrievedMemory], list[GroupMemoryHit]]:
        options = {"observation": observation} if observation is not None else {}
        return self.memory.search(query, limit=limit, **options), self.retrieve_private_group(
            query, conversation_id, **options
        )

    def group_retrieval_halted(self, raw_group_id: int | str) -> bool:
        return self._is_group_halted(derive_group_key(raw_group_id, self.group_store.id_key))

    def _is_group_halted(self, group_key: str) -> bool:
        return self.db.query_one("SELECT 1 FROM runtime_flags WHERE key=?", (_FLAG_PREFIX + group_key,)) is not None

    def retrieve_for_group(self, raw_group_id, raw_user_id, query: str) -> dict[str, list]:
        result = {"group_memory": [], "owner_public_profile": []}
        if not self.settings.memory_fusion_enabled:
            return result
        group = derive_group_key(raw_group_id, self.group_store.id_key)
        member = derive_member_key(group, raw_user_id, self.group_store.id_key)
        person = derive_person_key(raw_user_id, self.group_store.id_key)
        flag = _FLAG_PREFIX + group
        if self._is_group_halted(group):
            return result
        hits, profiles = self._load_group_candidates(group, member, person, query)
        with self.db.locked():
            if self._is_group_halted(group):
                return result
            if not self._group_output_allowed(group, member, person, hits, profiles):
                stamp = now_iso()
                self.db.execute(
                    "INSERT OR IGNORE INTO runtime_flags (key, value, updated_at) VALUES (?, '1', ?)",
                    (flag, stamp),
                )
                self.blackbox.record(
                    "memory_fusion_boundary_violation", actor="memory_fusion",
                    summary="群记忆融合越界，已暂停该群检索",
                    risk="critical", payload={"group_key": group},
                )
                raise ScopeBoundaryViolationError("群记忆融合检索越界")
        return {"group_memory": hits, "owner_public_profile": profiles}

    def _load_group_candidates(self, group: str, member: str, person: str, query: str) -> tuple[list, list]:
        rows = self._group_rows(_GROUP_VISIBILITY, group, member)
        hits = self.group_store.rank_rows(rows, query)
        profiles = self.profiles.retrieve(query) if self.owner_key and hmac.compare_digest(person, self.owner_key) else []
        return hits, profiles

    def _group_output_allowed(self, group: str, member: str, person: str, hits: list, profiles: list) -> bool:
        if not isinstance(hits, list) or not isinstance(profiles, list):
            return False
        for hit in hits:
            if (
                not isinstance(hit, GroupMemoryHit) or hit.group_key != group or not hit.valid
                or hit.disclosure_scope not in {"group", "member"}
                or hit.disclosure_scope == "member" and hit.member_key != member
            ):
                return False
            rows = self._group_rows(_GROUP_VISIBILITY + " AND e.entry_id=? AND e.memory_id=?",
                                    group, member, hit.entry_id, hit.memory_id)
            if not rows or any(rows[0][key] != getattr(hit, key) for key in (
                "content", "summary", "member_key", "disclosure_scope", "semantic_type",
            )):
                return False
        if profiles and (
            len(profiles) > 2 or not self.owner_key or not hmac.compare_digest(person, self.owner_key)
        ):
            return False
        for item in profiles:
            if (not isinstance(item, dict) or item.keys() != {"profile_id", "public_statement", "category"}
                    or not all(isinstance(value, str) for value in item.values())):
                return False
            row = self.profiles.active(item["profile_id"])
            if not row or any(row[key] != value for key, value in item.items()):
                return False
            if not is_public_safe_eligible(item["public_statement"]):
                return False
        return True

    def align_private_preference(self, memory, conversation_id: str) -> int:
        if not self.is_owner_private(conversation_id) or memory.source_type != "USER_PROVIDED":
            return 0
        tags = set(memory.tags)
        explicit = bool(tags & {"context:correction", "context:correction_pending"})
        text = memory.summary if explicit else memory.content
        explicit = explicit or bool(re.match(r"^我(?:现在|目前|已经)", text))
        if memory.is_context_only and "context:correction_pending" not in tags:
            return 0
        decision = classify_group_utterance(text.strip().rstrip("。！! ").removesuffix("了"))
        if decision.semantic_type != "STABLE_PREFERENCE":
            return 0
        rows = self._group_rows(
            " AND e.is_owner=1 AND e.person_key=? AND e.semantic_type='STABLE_PREFERENCE' "
            "AND e.topic_key IN (?, ?) AND e.polarity<>?",
            self.owner_key, decision.topic_key, decision.topic_key + "了", decision.polarity,
        )
        with self.db.transaction(immediate=True):
            for row in rows:
                if explicit:
                    self.db.execute(
                        "UPDATE qq_group_memory_entries SET status='SUPERSEDED', updated_at=? "
                        "WHERE entry_id=? AND status='ACTIVE' AND is_owner=1 AND person_key=?",
                        (now_iso(), row["entry_id"], self.owner_key),
                    )
                else:
                    self.memory.register_conflict(memory.id, row["memory_id"], "主人跨场景偏好待核查")
        return len(rows)

    def curate_public_profiles(self) -> int:
        if not self.is_owner_private("default"):
            return 0
        count = 0
        for memory in self.memory.list(limit=100, mem_type="user"):
            if (
                self.owner_tag not in memory.tags or memory.reinforcement < 2
                or memory.stability * memory.stability_multiplier < 0.70
                or not is_public_safe_eligible(memory)
            ):
                continue
            statement = memory.assertion_text
            decision = classify_group_utterance(statement)
            if decision.semantic_type != "STABLE_PREFERENCE":
                continue
            try:
                self.profiles.add(
                    statement, topic_key=decision.topic_key, source_memory_id=memory.id,
                    approval_source="sleep_curated", auto_activate=(
                        self.settings.public_safe_auto_activate and memory.confidence >= 0.8
                    ),
                )
            except ValueError:
                continue
            count += 1
        return count
