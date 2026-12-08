"""Phase 4 isolated group long-term memory preparation (4A / 4B / 4C).

Key guarantees:
1. 4A Source & Admission:
   - Stable HMAC pseudonymous `group_key` and `member_key`; display names are
     auxiliary hints only and never merge homonymous members.
   - Raw group/member numeric IDs are forbidden in stored memory content/summary.
   - Admits stable preferences (preserving exact negation polarity), explicit
     commitments (with independent ACTIVE/COMPLETED/CANCELLED/EXPIRED state),
     and topics with >= 3 independent occurrences.
   - Quarantines hypotheses, conditionals, third-party reported speech, jokes,
     transient emotions, and non-assertions; insufficient evidence enters
     PENDING_CONFIRMATION with TTL instead of inflating confidence.
2. 4B Scope-First Retrieval + Circuit Breaker:
   - Filters strictly by channel -> group_key -> member_key / disclosure_scope
     -> active validity BEFORE computing relevance scores.
   - Private/main memories and other groups' memories are unreachable.
   - Post-check invariant trips `retrieval_halted = True` and raises
     `ScopeBoundaryViolationError` if any out-of-scope item ever reaches output.
3. 4C Decay, Correction, Retraction & Backup Replay:
   - Uses CandidateRetentionStrategy without overwriting production MFRS.
   - Corrections create version links and mark old records SUPERSEDED.
   - Retractions purge content, vectors, relations, local caches, and write
     durable tombstones into `qq_group_material_tombstones` so BackupManager
     restore automatically replays deletions.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from blackbox.blackbox_manager import BlackboxManager
from config.settings import Settings
from core.utils import GENERIC_QUERY_TOKENS, clamp, json_dumps, json_loads, keywords, new_id
from memory.dialogue_context import classify_dialogue
from memory.memory_manager import MemoryManager
from memory.memory_types import (
    GROUP_LEARNING_SCOPE,
    Lifecycle,
    MemoryCandidate,
    MemoryType,
    ProtectionLevel,
    SourceType,
)
from mfrs.candidate_strategy import CandidateRetentionStrategy
from storage.database import Database


GROUP_MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS qq_group_memory_entries (
    entry_id TEXT PRIMARY KEY,
    memory_id TEXT UNIQUE,
    group_key TEXT NOT NULL,
    member_key TEXT NOT NULL,
    display_hint TEXT NOT NULL DEFAULT '',
    semantic_type TEXT NOT NULL CHECK (semantic_type IN (
        'STABLE_PREFERENCE', 'EXPLICIT_COMMITMENT', 'REPEATED_TOPIC', 'PENDING_CANDIDATE'
    )),
    polarity TEXT NOT NULL DEFAULT 'neutral' CHECK (polarity IN ('positive', 'negative', 'neutral')),
    topic_key TEXT NOT NULL DEFAULT '',
    disclosure_scope TEXT NOT NULL CHECK (disclosure_scope IN ('member', 'group')),
    status TEXT NOT NULL CHECK (status IN (
        'ACTIVE', 'PENDING_CONFIRMATION', 'SUPERSEDED', 'RETRACTED', 'EXPIRED'
    )),
    commitment_status TEXT CHECK (
        commitment_status IS NULL OR commitment_status IN ('ACTIVE', 'COMPLETED', 'CANCELLED', 'EXPIRED')
    ),
    due_at TEXT,
    valid_until TEXT,
    superseded_by TEXT,
    supersedes TEXT,
    helpful_uses INTEGER NOT NULL DEFAULT 0 CHECK (helpful_uses >= 0),
    helpful_turn_hashes TEXT NOT NULL DEFAULT '[]',
    independent_count INTEGER NOT NULL DEFAULT 1 CHECK (independent_count >= 1),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_qq_group_memory_scope
    ON qq_group_memory_entries(group_key, status, disclosure_scope, member_key);
"""

_JOKE_MARKERS = re.compile(
    r"(?:哈哈+|嘿嘿+|笑死|开玩笑|逗你玩|闹着玩|狗头|滑稽|\[doge\]|/doge|xswl|2333+)",
    re.IGNORECASE,
)
_TRANSIENT_EMOTION = re.compile(
    r"^(?:(?:我)?(?:今天|现在|刚刚|刚才|这会儿)?(?:好|太|真|超|有点)?"
    r"(?:困|累|烦死?|饿死?|气死?|郁闷|无语|崩溃|开心|激动)[啊呀啦了！!。~～,， ]*)+$"
)
_GROUP_SPEECH_PREFIX = re.compile(
    r"^(?:(?:爱莉希雅|爱莉)(?:[，,:：。！!、\s]+|(?=我))|"
    r"(?:你好|早上好|晚上好|嗨)[，,:：。！!、\s]+|"
    r"(?:其实|顺便说一下|顺便说下|顺便一提|对了|话说)[，,:：。！!、\s]*)+"
)
_COMMITMENT_PATTERN = re.compile(
    r"(?:^(?:(?:我们|咱们|大家)(?:就|都|已经)?\s*)?(?:说好|定好)|约定|约好|记得提醒|"
    r"周[一二三四五六日天]|明天|后天|下周|\d{1,2}月\d{1,2}[日号]|\d{1,2}:\d{2}|今晚|明早).*"
    r"(?:一起|开会|复盘|联机|提交|交稿|讨论|见|提醒|对账|演练)"
)
_PREFERENCE_PATTERN = re.compile(
    r"^我\s*(?:平时|一直|一向|通常|从来|现在|目前)?\s*(不)?"
    r"(喜欢|讨厌|最爱|爱吃|爱喝|爱用|爱玩|爱|习惯|偏好|吃|喝|玩(?![了过着]))(.+)$"
)
_SCHEDULE_QUERY_HINTS = ("约定", "安排", "什么时候", "几点", "周几", "计划", "复盘", "开会", "联机", "交稿", "提醒")
_RAW_ID_DIGITS = re.compile(r"(?<!\d)\d{6,20}(?!\d)")


class GroupMemoryError(RuntimeError):
    pass


class ScopeBoundaryViolationError(GroupMemoryError):
    """Raised and halts the retriever if any out-of-scope record reaches output."""


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    admitted: bool
    status: str  # ACTIVE / PENDING_CONFIRMATION / QUARANTINED
    semantic_type: str
    normalized_statement: str
    topic_key: str
    polarity: str = "neutral"
    disclosure_scope: str = "member"
    reason: str = ""


@dataclass(frozen=True, slots=True)
class GroupMemoryHit:
    entry_id: str
    memory_id: str
    group_key: str
    member_key: str
    display_hint: str
    content: str
    summary: str
    semantic_type: str
    polarity: str
    disclosure_scope: str
    source_type: str
    valid: bool
    commitment_status: str | None
    due_at: str | None
    version: int
    score: float
    relevance: float
    helpful_uses: int
    reasons: tuple[str, ...] = ()


def derive_group_key(raw_group_id: int | str, id_key: str) -> str:
    if not isinstance(id_key, str) or len(id_key) < 16:
        raise GroupMemoryError("群标识派生密钥未配置或强度不足")
    raw = str(raw_group_id).strip()
    if not re.fullmatch(r"[1-9]\d{0,19}", raw):
        raise GroupMemoryError("群号格式无效")
    return hmac.new(
        id_key.encode("utf-8"), b"qq-group:" + raw.encode("ascii"), hashlib.sha256
    ).hexdigest()[:32]


def derive_member_key(group_key: str, raw_user_id: int | str, id_key: str) -> str:
    if not isinstance(id_key, str) or len(id_key) < 16:
        raise GroupMemoryError("成员标识派生密钥未配置或强度不足")
    if not re.fullmatch(r"[a-f0-9]{32}", str(group_key)):
        raise GroupMemoryError("group_key 格式无效")
    raw = str(raw_user_id).strip()
    if not re.fullmatch(r"[1-9]\d{0,19}", raw):
        raise GroupMemoryError("成员账号格式无效")
    payload = f"qq-member:{group_key}:{raw}".encode("ascii")
    return hmac.new(id_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()[:32]


def derive_person_key(raw_user_id: int | str, id_key: str) -> str:
    if not isinstance(id_key, str) or len(id_key) < 16:
        raise GroupMemoryError("人物标识派生密钥未配置或强度不足")
    raw = str(raw_user_id).strip()
    if not re.fullmatch(r"[1-9][0-9]{0,19}", raw):
        raise GroupMemoryError("成员账号格式无效")
    return hmac.new(
        id_key.encode("utf-8"), b"qq-person:" + raw.encode("ascii"), hashlib.sha256
    ).hexdigest()[:32]


def ensure_group_memory_schema(connection) -> None:
    for statement in GROUP_MEMORY_SCHEMA.strip().split(";"):
        if statement.strip():
            connection.execute(statement)
    columns = {column[1] for column in connection.execute("PRAGMA table_info(qq_group_memory_entries)")}
    if "person_key" not in columns:
        connection.execute("ALTER TABLE qq_group_memory_entries ADD COLUMN person_key TEXT NOT NULL DEFAULT ''")
    if "is_owner" not in columns:
        connection.execute(
            "ALTER TABLE qq_group_memory_entries ADD COLUMN is_owner INTEGER NOT NULL DEFAULT 0 "
            "CHECK (is_owner IN (0, 1))"
        )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_qq_group_memory_owner "
        "ON qq_group_memory_entries(is_owner, status, person_key)"
    )


def replay_group_entry_tombstones(connection, stamp: str) -> int:
    connection.execute(
        "DELETE FROM qq_group_memory_entries WHERE memory_id IS NULL AND entry_id IN ("
        "SELECT substr(material_id, 8) FROM qq_group_material_tombstones WHERE "
        "substr(material_id, 1, 7)='gentry:' AND memory_id IS NULL)"
    )
    return connection.execute(
        "UPDATE qq_group_memory_entries SET status='RETRACTED', updated_at=? "
        "WHERE status<>'RETRACTED' AND memory_id IN (SELECT memory_id FROM qq_group_material_tombstones)",
        (stamp,),
    ).rowcount


def sanitize_display_hint(name: str, *, raw_ids: tuple[str, ...] = ()) -> str:
    cleaned = " ".join(str(name or "").split()).strip()
    for raw in raw_ids:
        if raw:
            cleaned = cleaned.replace(raw, "")
    cleaned = _RAW_ID_DIGITS.sub("", cleaned).strip()
    return cleaned[:32] or "群成员"


def scrub_raw_identities(text: str, raw_ids: tuple[str, ...] = ()) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    for raw in raw_ids:
        if raw and len(raw) >= 5:
            cleaned = cleaned.replace(raw, "[已脱敏标识]")
    cleaned = _RAW_ID_DIGITS.sub("[已脱敏号码]", cleaned)
    return cleaned


def classify_group_utterance(
    text: str,
    *,
    independent_occurrences: int = 1,
    explicit_commitment_due: str | None = None,
) -> AdmissionDecision:
    value = " ".join(str(text or "").split()).strip().rstrip("。！! ")
    value = _GROUP_SPEECH_PREFIX.sub("", value)
    if not value:
        return AdmissionDecision(
            False, "QUARANTINED", "PENDING_CANDIDATE", "", "", reason="empty_input"
        )
    if value.endswith(("？", "?")) or any(q in value for q in ("吗", "怎么看", "是不是", "好不好")):
        return AdmissionDecision(
            False, "QUARANTINED", "PENDING_CANDIDATE", value, "", reason="question_not_fact"
        )
    if _JOKE_MARKERS.search(value):
        return AdmissionDecision(
            False, "QUARANTINED", "PENDING_CANDIDATE", value, "", reason="joke_or_playful"
        )
    if _TRANSIENT_EMOTION.match(value):
        return AdmissionDecision(
            False, "QUARANTINED", "PENDING_CANDIDATE", value, "", reason="transient_emotion"
        )

    dialogue = classify_dialogue(value)
    if dialogue.kind in {"hypothesis", "conditional"}:
        return AdmissionDecision(
            False, "QUARANTINED", "PENDING_CANDIDATE", value, "", reason=f"non_fact_{dialogue.kind}"
        )
    if dialogue.kind == "reported":
        return AdmissionDecision(
            False, "QUARANTINED", "PENDING_CANDIDATE", value, "", reason="third_party_reported"
        )
    if dialogue.kind == "non_assertion":
        return AdmissionDecision(
            False, "QUARANTINED", "PENDING_CANDIDATE", value, "", reason="negated_speech_non_assertion"
        )
    if dialogue.kind == "uncertain":
        return AdmissionDecision(
            False,
            "PENDING_CONFIRMATION",
            "PENDING_CANDIDATE",
            value,
            "uncertain:" + value[:24],
            reason="uncertain_needs_confirmation",
        )

    # 明确约定
    if explicit_commitment_due or _COMMITMENT_PATTERN.search(value):
        topic = "commitment:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return AdmissionDecision(
            True,
            "ACTIVE",
            "EXPLICIT_COMMITMENT",
            value,
            topic,
            polarity="neutral",
            disclosure_scope="group",
            reason="explicit_commitment",
        )

    # 稳定个人偏好（严格保留肯定/否定极性）
    pref_match = _PREFERENCE_PATTERN.match(value)
    if pref_match:
        negated = bool(pref_match.group(1))
        verb = pref_match.group(2)
        obj = pref_match.group(3).strip()
        # 过滤掉带假设/转折尾巴的句子
        if (negated and verb == "讨厌"
                or any(marker in obj for marker in ("如果", "假如", "不过偶尔", "开玩笑", "别人说"))):
            return AdmissionDecision(
                False,
                "PENDING_CONFIRMATION",
                "PENDING_CANDIDATE",
                value,
                f"pref:{obj[:20]}",
                reason="ambiguous_preference_clause",
            )
        canonical_obj = re.sub(r"^吃(.+)$", r"\1", obj) if verb in {"喜欢", "爱吃", "讨厌", "最爱", "爱"} else obj
        polarity = "negative" if negated or verb == "讨厌" else "positive"
        statement = f"该成员{'不' if negated else ''}{verb}{obj}"
        return AdmissionDecision(
            True,
            "ACTIVE",
            "STABLE_PREFERENCE",
            statement,
            f"pref:{canonical_obj}",
            polarity=polarity,
            disclosure_scope="member",
            reason="explicit_stable_preference",
        )

    # 普通话题：需要至少 3 次独立出现才进入稳定主题记忆，否则进入待确认队列（到期自动清理）
    topic_tokens = sorted(t for t in keywords(value) if t not in GENERIC_QUERY_TOKENS)[:4]
    topic_key = "topic:" + ("_".join(topic_tokens) if topic_tokens else hashlib.sha256(value.encode("utf-8")).hexdigest()[:10])
    if independent_occurrences >= 3:
        return AdmissionDecision(
            True,
            "ACTIVE",
            "REPEATED_TOPIC",
            f"群内多次独立讨论主题：{value}",
            topic_key,
            polarity="neutral",
            disclosure_scope="group",
            reason="repeated_independent_topic",
        )
    return AdmissionDecision(
        False,
        "PENDING_CONFIRMATION",
        "PENDING_CANDIDATE",
        value,
        topic_key,
        polarity="neutral",
        disclosure_scope="group",
        reason="insufficient_independent_occurrences",
    )


class GroupMemoryStore:
    """Isolated Phase 4 group memory store & scope-first retriever."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        memory_manager: MemoryManager,
        blackbox: BlackboxManager | None = None,
        *,
        id_key: str,
        owner_person_key: str = "",
        clock: Callable[[], datetime] | None = None,
        pending_ttl_days: int = 7,
        default_validity_days: int = 90,
    ) -> None:
        if not isinstance(id_key, str) or len(id_key) < 16:
            raise GroupMemoryError("GroupMemoryStore 需要至少 16 字符的独立 id_key")
        self.db = db
        self.settings = settings
        self.memory = memory_manager
        self.blackbox = blackbox
        self.id_key = id_key
        self.owner_person_key = owner_person_key if re.fullmatch(r"[0-9a-f]{32}", owner_person_key) else ""
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.pending_ttl_days = max(1, int(pending_ttl_days))
        self.default_validity_days = max(1, int(default_validity_days))
        self.candidate_mfrs = CandidateRetentionStrategy(
            half_life_days=settings.memory_half_life_days
        )
        self.retrieval_halted = False
        self.halt_reason = ""
        self._summary_cache: dict[str, str] = {}
        self._query_cache: dict[tuple[str, str, str], list[GroupMemoryHit]] = {}
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self.db.transaction(immediate=True) as connection:
            ensure_group_memory_schema(connection)

    def _identify(self, raw_user_id: int | str) -> tuple[str, int]:
        person_key = derive_person_key(raw_user_id, self.id_key)
        is_owner = int(bool(self.owner_person_key) and hmac.compare_digest(person_key, self.owner_person_key))
        return person_key, is_owner

    @staticmethod
    def _iso(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _parse(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _invalidate_caches(self) -> None:
        self._summary_cache.clear()
        self._query_cache.clear()

    def _audit(self, event_type: str, summary: str, *, risk: str = "medium", payload: dict[str, Any] | None = None) -> None:
        if self.blackbox is None:
            return
        self.blackbox.record(
            event_type,
            actor="group_memory_phase4",
            summary=summary,
            risk=risk,
            payload=payload or {},
        )

    def ingest_candidate(
        self,
        *,
        raw_group_id: int | str,
        raw_user_id: int | str,
        display_name: str,
        text: str,
        independent_occurrences: int = 1,
        due_at: str | None = None,
        validity_days: int | None = None,
    ) -> dict[str, Any]:
        group_key = derive_group_key(raw_group_id, self.id_key)
        member_key = derive_member_key(group_key, raw_user_id, self.id_key)
        identity = self._identify(raw_user_id)
        raw_ids = (str(raw_group_id).strip(), str(raw_user_id).strip())
        hint = sanitize_display_hint(display_name, raw_ids=raw_ids)
        scrubbed_text = scrub_raw_identities(text, raw_ids=raw_ids)

        # 检查是否是明确纠正短语
        dialogue = classify_dialogue(_GROUP_SPEECH_PREFIX.sub("", scrubbed_text))
        if dialogue.kind == "correction" and dialogue.claim:
            return self.correct_preference(
                raw_group_id=raw_group_id,
                raw_user_id=raw_user_id,
                display_name=display_name,
                new_claim_text=dialogue.claim,
            )

        decision = classify_group_utterance(
            scrubbed_text,
            independent_occurrences=independent_occurrences,
            explicit_commitment_due=due_at,
        )
        now_dt = self.clock()
        now_str = self._iso(now_dt)

        if decision.status == "QUARANTINED":
            self._audit(
                "group_memory_quarantined",
                f"群消息未写入长期记忆：{decision.reason}",
                risk="low",
                payload={"group_key": group_key, "reason": decision.reason},
            )
            return {
                "stored": False,
                "status": "QUARANTINED",
                "reason": decision.reason,
                "group_key": group_key,
                "member_key": member_key,
            }

        if decision.status == "PENDING_CONFIRMATION":
            entry_id = new_id("gme")
            expires_str = self._iso(now_dt + timedelta(days=self.pending_ttl_days))
            with self.db.transaction(immediate=True):
                self.db.execute(
                    """
                    INSERT INTO qq_group_memory_entries
                    (entry_id, memory_id, group_key, member_key, display_hint,
                     semantic_type, polarity, topic_key, disclosure_scope, status,
                     commitment_status, due_at, valid_until, helpful_uses,
                     independent_count, version, created_at, updated_at, person_key, is_owner)
                    VALUES (?, NULL, ?, ?, ?, 'PENDING_CANDIDATE', ?, ?, ?, 'PENDING_CONFIRMATION',
                            NULL, NULL, ?, 0, ?, 1, ?, ?, ?, ?)
                    """,
                    (
                        entry_id, group_key, member_key, hint,
                        decision.polarity, decision.topic_key, decision.disclosure_scope,
                        expires_str, max(1, int(independent_occurrences)), now_str, now_str, *identity,
                    ),
                )
            return {
                "stored": False,
                "status": "PENDING_CONFIRMATION",
                "entry_id": entry_id,
                "reason": decision.reason,
                "valid_until": expires_str,
                "group_key": group_key,
                "member_key": member_key,
            }

        # ACTIVE 候选：若同一成员同一 topic_key 已有相反极性的稳定偏好，自动按版本纠正替换
        existing = self.db.query_one(
            "SELECT * FROM qq_group_memory_entries "
            "WHERE group_key = ? AND member_key = ? AND topic_key = ? AND status = 'ACTIVE'",
            (group_key, member_key, decision.topic_key),
        )
        if existing:
            if decision.semantic_type != "STABLE_PREFERENCE" or existing["polarity"] == decision.polarity:
                if (existing["person_key"], existing["is_owner"]) != identity:
                    self.db.execute(
                        "UPDATE qq_group_memory_entries SET person_key=?, is_owner=? WHERE entry_id=?",
                        (*identity, existing["entry_id"]),
                    )
                return {
                    "stored": True,
                    "deduplicated": True,
                    "status": "ACTIVE",
                    "entry_id": existing["entry_id"],
                    "memory_id": existing["memory_id"],
                    "group_key": group_key,
                    "member_key": member_key,
                }
            return self._supersede_entry(
                dict(existing),
                decision=decision,
                display_hint=hint,
                now_dt=now_dt,
                identity=identity,
            )

        ttl_days = validity_days if validity_days is not None else self.default_validity_days
        valid_until = due_at if (decision.semantic_type == "EXPLICIT_COMMITMENT" and due_at) else self._iso(
            now_dt + timedelta(days=max(1, int(ttl_days)))
        )
        commitment_status = "ACTIVE" if decision.semantic_type == "EXPLICIT_COMMITMENT" else None
        statement = scrub_raw_identities(decision.normalized_statement, raw_ids=raw_ids)
        summary = f"[{decision.semantic_type}] {statement[:80]}"
        scope_tags = [
            GROUP_LEARNING_SCOPE,
            f"context:qq_member:{member_key}",
            f"scope:qq_group:{group_key}",
            f"scope:qq_member:{member_key}",
            f"gmem_type:{decision.semantic_type}",
            f"gmem_disclosure:{decision.disclosure_scope}",
            f"gmem_polarity:{decision.polarity}",
        ]
        entry_id = new_id("gme")
        with self.db.transaction(immediate=True):
            memory = self.memory.write(MemoryCandidate(
                content=statement,
                mem_type=MemoryType.USER.value if decision.semantic_type == "STABLE_PREFERENCE" else MemoryType.EPISODIC.value,
                source_type=SourceType.USER_PROVIDED.value,
                summary=summary,
                source_ref=f"qq_group:{group_key}:{member_key}",
                confidence=0.55,
                importance=0.70 if decision.semantic_type == "EXPLICIT_COMMITMENT" else 0.65,
                context_score=0.60,
                stability=0.75 if decision.semantic_type == "STABLE_PREFERENCE" else 0.55,
                personal=0.30,
                emotion=0.0,
                quality=0.65,
                protection_level=ProtectionLevel.NORMAL.value,
                privacy_level="sensitive",
                tags=scope_tags,
                evidence=[f"group:{group_key}"],
            ))
            # 对齐记忆创建时间与当前时钟（支持跨日时间模拟评测）
            self.db.execute(
                "UPDATE memories SET created_at = ?, updated_at = ? WHERE id = ?",
                (now_str, now_str, memory.id),
            )
            self.db.execute(
                """
                INSERT INTO qq_group_memory_entries
                (entry_id, memory_id, group_key, member_key, display_hint,
                 semantic_type, polarity, topic_key, disclosure_scope, status,
                 commitment_status, due_at, valid_until, helpful_uses,
                 independent_count, version, created_at, updated_at, person_key, is_owner)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, 0, ?, 1, ?, ?, ?, ?)
                """,
                (
                    entry_id, memory.id, group_key, member_key, hint,
                    decision.semantic_type, decision.polarity, decision.topic_key,
                    decision.disclosure_scope, commitment_status, due_at, valid_until,
                    max(1, int(independent_occurrences)), now_str, now_str, *identity,
                ),
            )
        self._summary_cache[memory.id] = summary
        self._query_cache.clear()
        return {
            "stored": True,
            "status": "ACTIVE",
            "entry_id": entry_id,
            "memory_id": memory.id,
            "semantic_type": decision.semantic_type,
            "polarity": decision.polarity,
            "group_key": group_key,
            "member_key": member_key,
        }

    def _supersede_entry(
        self,
        previous_entry: dict[str, Any],
        *,
        decision: AdmissionDecision,
        display_hint: str,
        now_dt: datetime,
        identity: tuple[str, int],
    ) -> dict[str, Any]:
        now_str = self._iso(now_dt)
        old_memory_id = previous_entry["memory_id"]
        new_version = int(previous_entry["version"]) + 1
        valid_until = self._iso(now_dt + timedelta(days=self.default_validity_days))
        scope_tags = [
            GROUP_LEARNING_SCOPE,
            f"context:qq_member:{previous_entry['member_key']}",
            f"scope:qq_group:{previous_entry['group_key']}",
            f"scope:qq_member:{previous_entry['member_key']}",
            f"gmem_type:{decision.semantic_type}",
            f"gmem_disclosure:{decision.disclosure_scope}",
            f"gmem_polarity:{decision.polarity}",
            "context:correction",
        ]
        new_entry_id = new_id("gme")
        with self.db.transaction(immediate=True):
            new_memory = self.memory.write(MemoryCandidate(
                content=decision.normalized_statement,
                mem_type=MemoryType.USER.value,
                source_type=SourceType.USER_PROVIDED.value,
                summary=f"[{decision.semantic_type}] {decision.normalized_statement[:80]}",
                source_ref=f"qq_group:{previous_entry['group_key']}:{previous_entry['member_key']}",
                confidence=0.60,
                importance=0.68,
                context_score=0.65,
                stability=0.75,
                personal=0.30,
                emotion=0.0,
                quality=0.70,
                protection_level=ProtectionLevel.NORMAL.value,
                privacy_level="sensitive",
                tags=scope_tags,
                evidence=[f"supersedes:{old_memory_id}"],
            ))
            self.db.execute(
                "UPDATE memories SET created_at = ?, updated_at = ?, version = ? WHERE id = ?",
                (now_str, now_str, new_version, new_memory.id),
            )
            if old_memory_id:
                self.memory.archive(old_memory_id, reason=f"被新版本 {new_memory.id} 纠正替代")
                old_mem = self.memory.get(old_memory_id)
                self.db.execute(
                    "UPDATE memories SET tags = ?, updated_at = ? WHERE id = ?",
                    (json_dumps([*old_mem.tags, "context:retracted", f"superseded_by:{new_memory.id}"]), now_str, old_memory_id),
                )
                self.memory.link(new_memory.id, old_memory_id, "corrects", weight=1.0)
            self.db.execute(
                "UPDATE qq_group_memory_entries SET status = 'SUPERSEDED', superseded_by = ?, updated_at = ? "
                "WHERE entry_id = ?",
                (new_entry_id, now_str, previous_entry["entry_id"]),
            )
            self.db.execute(
                """
                INSERT INTO qq_group_memory_entries
                (entry_id, memory_id, group_key, member_key, display_hint,
                 semantic_type, polarity, topic_key, disclosure_scope, status,
                 commitment_status, due_at, valid_until, supersedes, helpful_uses,
                 independent_count, version, created_at, updated_at, person_key, is_owner)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', NULL, NULL, ?, ?, 0, 1, ?, ?, ?, ?, ?)
                """,
                (
                    new_entry_id, new_memory.id, previous_entry["group_key"],
                    previous_entry["member_key"], display_hint,
                    decision.semantic_type, decision.polarity, decision.topic_key,
                    decision.disclosure_scope, valid_until, previous_entry["entry_id"],
                    new_version, now_str, now_str, *identity,
                ),
            )
        self.memory._store_vector(
            new_memory.id,
            decision.normalized_statement,
            expected_version=new_version,
        )
        self._invalidate_caches()
        return {
            "stored": True,
            "corrected": True,
            "status": "ACTIVE",
            "entry_id": new_entry_id,
            "memory_id": new_memory.id,
            "superseded_entry_id": previous_entry["entry_id"],
            "superseded_memory_id": old_memory_id,
            "version": new_version,
            "polarity": decision.polarity,
        }

    def correct_preference(
        self,
        *,
        raw_group_id: int | str,
        raw_user_id: int | str,
        display_name: str,
        new_claim_text: str,
    ) -> dict[str, Any]:
        group_key = derive_group_key(raw_group_id, self.id_key)
        member_key = derive_member_key(group_key, raw_user_id, self.id_key)
        raw_ids = (str(raw_group_id).strip(), str(raw_user_id).strip())
        hint = sanitize_display_hint(display_name, raw_ids=raw_ids)
        scrubbed = scrub_raw_identities(new_claim_text, raw_ids=raw_ids)
        decision = classify_group_utterance(scrubbed)
        if not decision.admitted or decision.semantic_type != "STABLE_PREFERENCE":
            return {"stored": False, "status": "QUARANTINED", "reason": "invalid_correction_claim"}
        existing = self.db.query_one(
            "SELECT * FROM qq_group_memory_entries "
            "WHERE group_key = ? AND member_key = ? AND topic_key = ? AND status = 'ACTIVE'",
            (group_key, member_key, decision.topic_key),
        )
        if existing is None:
            return self.ingest_candidate(
                raw_group_id=raw_group_id,
                raw_user_id=raw_user_id,
                display_name=display_name,
                text=scrubbed,
            )
        return self._supersede_entry(
            dict(existing),
            decision=decision,
            display_hint=hint,
            now_dt=self.clock(),
            identity=self._identify(raw_user_id),
        )

    def retract_memory(self, memory_id: str, *, authorized_by: str = "member_request") -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT * FROM qq_group_memory_entries WHERE memory_id = ?", (memory_id,)
        )
        if row is None:
            raise KeyError(f"群记忆条目不存在：{memory_id}")
        now_str = self._iso(self.clock())
        with self.db.transaction(immediate=True):
            deleted = self.memory.delete(
                memory_id,
                reason="群长期记忆撤回清理",
                authorized_by=self.memory.subject_id,
                force=True,
            )
            if not deleted.get("deleted"):
                raise GroupMemoryError(f"底层记忆删除未完成：{memory_id}")
            self.db.execute(
                "UPDATE qq_group_memory_entries SET status = 'RETRACTED', updated_at = ? "
                "WHERE memory_id = ?",
                (now_str, memory_id),
            )
            # 写入持久墓碑表：BackupManager.restore() 会自动回放并清除旧备份中的该记忆
            self.db.execute(
                "INSERT OR REPLACE INTO qq_group_material_tombstones (material_id, memory_id) "
                "VALUES (?, ?)",
                (f"gmem:{memory_id}", memory_id),
            )
        self._invalidate_caches()
        self._audit(
            "group_memory_retracted",
            f"撤回群记忆并清理索引与缓存：{memory_id}",
            risk="high",
            payload={"memory_id": memory_id, "actor": authorized_by},
        )
        return {"retracted": True, "memory_id": memory_id}

    def sync_after_backup_restore(self) -> int:
        """Replays tombstones onto qq_group_memory_entries & clears caches after DB restore."""
        self._invalidate_caches()
        self._ensure_schema()
        with self.db.transaction(immediate=True) as connection:
            return replay_group_entry_tombstones(connection, self._iso(self.clock()))

    def update_commitment_status(self, memory_id: str, status: str) -> dict[str, Any]:
        if status not in {"COMPLETED", "CANCELLED"}:
            raise ValueError("约定状态仅支持更新为 COMPLETED 或 CANCELLED")
        row = self.db.query_one(
            "SELECT * FROM qq_group_memory_entries WHERE memory_id = ? AND semantic_type = 'EXPLICIT_COMMITMENT'",
            (memory_id,),
        )
        if row is None:
            raise KeyError(f"约定条目不存在：{memory_id}")
        now_str = self._iso(self.clock())
        with self.db.transaction(immediate=True):
            self.db.execute(
                "UPDATE qq_group_memory_entries SET commitment_status = ?, status = 'EXPIRED', updated_at = ? "
                "WHERE memory_id = ?",
                (status, now_str, memory_id),
            )
            self.memory.archive(memory_id, reason=f"群约定已变更为 {status}")
        self._invalidate_caches()
        return {"memory_id": memory_id, "commitment_status": status}

    def record_helpful_use(
        self,
        memory_id: str,
        *,
        evidence_turn_id: str,
        from_model_self_echo: bool = False,
    ) -> bool:
        """Increments helpful_uses only for distinct real helpful answers, never model self-echo."""
        if from_model_self_echo or not evidence_turn_id or not evidence_turn_id.strip():
            return False
        turn_hash = hashlib.sha256(evidence_turn_id.strip().encode("utf-8")).hexdigest()[:16]
        now_str = self._iso(self.clock())
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT * FROM qq_group_memory_entries WHERE memory_id = ? AND status = 'ACTIVE'",
                (memory_id,),
            )
            if row is None:
                return False
            seen: list[str] = json_loads(row["helpful_turn_hashes"], []) or []
            if turn_hash in seen:
                return False
            seen = (seen + [turn_hash])[-50:]
            self.db.execute(
                "UPDATE qq_group_memory_entries SET helpful_uses = helpful_uses + 1, "
                "helpful_turn_hashes = ?, updated_at = ? WHERE entry_id = ?",
                (json_dumps(seen), now_str, row["entry_id"]),
            )
        self._query_cache.clear()
        return True

    def expire_due(self) -> dict[str, int]:
        now_str = self._iso(self.clock())
        expired_pending = 0
        expired_commitments = 0
        expired_validity = 0
        with self.db.transaction(immediate=True):
            retracted = self.db.execute(
                "UPDATE qq_group_memory_entries SET status = 'RETRACTED', updated_at = ? "
                "WHERE status = 'ACTIVE' AND memory_id IS NOT NULL AND NOT EXISTS ("
                "SELECT 1 FROM memories WHERE id = qq_group_memory_entries.memory_id AND lifecycle <> 'DELETED')",
                (now_str,),
            ).rowcount
            expired_pending = self.db.execute(
                "UPDATE qq_group_memory_entries SET status = 'EXPIRED', updated_at = ? "
                "WHERE status = 'PENDING_CONFIRMATION' AND valid_until IS NOT NULL AND valid_until <= ?",
                (now_str, now_str),
            ).rowcount
            due_commitments = self.db.query(
                "SELECT entry_id, memory_id FROM qq_group_memory_entries "
                "WHERE status = 'ACTIVE' AND semantic_type = 'EXPLICIT_COMMITMENT' "
                "AND commitment_status = 'ACTIVE' AND due_at IS NOT NULL AND due_at <= ?",
                (now_str,),
            )
            for item in due_commitments:
                self.db.execute(
                    "UPDATE qq_group_memory_entries SET status = 'EXPIRED', commitment_status = 'EXPIRED', updated_at = ? "
                    "WHERE entry_id = ?",
                    (now_str, item["entry_id"]),
                )
                if item["memory_id"]:
                    self.memory.archive(item["memory_id"], reason="群约定已过截止时间")
                expired_commitments += 1
            overdue_active = self.db.query(
                "SELECT entry_id, memory_id FROM qq_group_memory_entries "
                "WHERE status = 'ACTIVE' AND semantic_type != 'EXPLICIT_COMMITMENT' "
                "AND valid_until IS NOT NULL AND valid_until <= ?",
                (now_str,),
            )
            for item in overdue_active:
                self.db.execute(
                    "UPDATE qq_group_memory_entries SET status = 'EXPIRED', updated_at = ? WHERE entry_id = ?",
                    (now_str, item["entry_id"]),
                )
                if item["memory_id"]:
                    self.memory.archive(item["memory_id"], reason="群记忆超过有效期")
                expired_validity += 1
        if retracted or expired_pending or expired_commitments or expired_validity:
            self._invalidate_caches()
        return {
            "expired_pending": expired_pending,
            "expired_commitments": expired_commitments,
            "expired_validity": expired_validity,
        }

    def reset_circuit_breaker(self) -> None:
        self.retrieval_halted = False
        self.halt_reason = ""

    def _enforce_boundary_invariants(
        self,
        hits: list[GroupMemoryHit],
        *,
        expected_group_key: str,
        expected_member_key: str | None,
    ) -> None:
        for hit in hits:
            mem = self.memory.get(hit.memory_id, include_deleted=True)
            violation = ""
            if not mem.is_group_learning or f"scope:qq_group:{expected_group_key}" not in mem.tags:
                violation = "cross_group_or_private_scope_leak"
            elif hit.group_key != expected_group_key:
                violation = "group_key_mismatch"
            elif hit.disclosure_scope == "member" and hit.member_key != expected_member_key:
                violation = "member_scope_mismatch"
            elif mem.lifecycle in {Lifecycle.DELETED.value, Lifecycle.ARCHIVED.value} or not hit.valid:
                violation = "inactive_or_retracted_memory_returned"
            if violation:
                self.retrieval_halted = True
                self.halt_reason = violation
                self._audit(
                    "group_memory_boundary_violation",
                    f"检测到群记忆越界命中，已熔断停止该检索路径：{violation}",
                    risk="high",
                    payload={"memory_id": hit.memory_id, "violation": violation},
                )
                raise ScopeBoundaryViolationError(f"群记忆检索越界熔断：{violation}")

    def retrieve(
        self,
        *,
        raw_group_id: int | str,
        raw_user_id: int | str | None,
        query: str,
        purpose: str = "group_reply",
        limit: int = 3,
        min_relevance: float = 0.25,
        candidate_loader: Callable[[str, str | None], list[dict[str, Any]]] | None = None,
    ) -> list[GroupMemoryHit]:
        if self.retrieval_halted:
            raise ScopeBoundaryViolationError(f"群记忆检索路径已因越界熔断暂停：{self.halt_reason}")
        self.expire_due()
        group_key = derive_group_key(raw_group_id, self.id_key)
        member_key = (
            derive_member_key(group_key, raw_user_id, self.id_key)
            if raw_user_id is not None else None
        )

        # 第一步：先按范围（群 + 成员披露权限 + 活动状态）过滤，绝不先全库扫相似度
        if candidate_loader is not None:
            scoped_rows = candidate_loader(group_key, member_key)
        else:
            if member_key is not None:
                scoped_rows = [
                    dict(r) for r in self.db.query(
                        """
                        SELECT e.*, m.content, m.summary, m.source_type, m.importance,
                               m.stability_multiplier, m.lifecycle, m.tags, m.created_at AS mem_created_at
                        FROM qq_group_memory_entries e
                        JOIN memories m ON m.id = e.memory_id
                        WHERE e.group_key = ?
                          AND e.status = 'ACTIVE'
                          AND m.lifecycle = 'ACTIVE'
                          AND (e.disclosure_scope = 'group' OR e.member_key = ?)
                        """,
                        (group_key, member_key),
                    )
                ]
            else:
                scoped_rows = [
                    dict(r) for r in self.db.query(
                        """
                        SELECT e.*, m.content, m.summary, m.source_type, m.importance,
                               m.stability_multiplier, m.lifecycle, m.tags, m.created_at AS mem_created_at
                        FROM qq_group_memory_entries e
                        JOIN memories m ON m.id = e.memory_id
                        WHERE e.group_key = ?
                          AND e.status = 'ACTIVE'
                          AND m.lifecycle = 'ACTIVE'
                          AND e.disclosure_scope = 'group'
                        """,
                        (group_key,),
                    )
                ]

        selected = self.rank_rows(scoped_rows, query, purpose=purpose, limit=limit, min_relevance=min_relevance)
        self._enforce_boundary_invariants(
            selected, expected_group_key=group_key, expected_member_key=member_key,
        )
        return selected

    def rank_rows(
        self, scoped_rows: list[dict[str, Any]], query: str, *,
        purpose: str = "group_reply", limit: int = 3, min_relevance: float = 0.25,
    ) -> list[GroupMemoryHit]:
        if not scoped_rows:
            return []
        now_dt = self.clock()
        # 剔除展示昵称词面干扰：同名“小明”不能靠昵称重合命中另一人的记忆
        hint_tokens: set[str] = set()
        for row in scoped_rows:
            if row.get("display_hint"):
                hint_tokens.update(keywords(row["display_hint"]))
        extra_generic = {
            "喜欢", "习惯", "偏好", "平时", "什么", "怎么", "吃什么", "喝什么", "该成员",
            "咱们", "大家", "请问", "多少", "真好", "好看", "可以", "要不要", "怎么样",
        }
        noisy_single_chars = {
            "天", "日", "月", "年", "点", "周", "晚", "早", "午", "群", "人", "事",
            "时", "候", "近", "最", "刚", "还", "再", "去", "来", "吃", "喝", "加",
            "真", "可", "或", "与", "及", "里", "外", "前", "后", "左", "右",
        }
        schedule_generic_bigrams = {
            "明天", "后天", "今晚", "晚上", "下午", "上午", "早上", "最近", "这周",
            "下周", "周五", "周六", "周日", "一起", "约定", "约好",
        }
        is_schedule_query = purpose == "commitment_check" or any(
            marker in query for marker in _SCHEDULE_QUERY_HINTS
        )
        is_explicit_commitment_list = purpose == "commitment_check" or any(
            phrase in query for phrase in ("有什么约定", "约定了什么", "哪些约定", "近期约定")
        )
        effective_query = query
        if self.settings.memory_fusion_enabled:
            effective_query = re.sub(
                r"群聊|群里|群内|群中|群消息|说过|提到|讨论过|讨论了|记不记得|还记得|"
                r"约定(?:了)?|记下(?:的)?|哪些|什么|有没有|是不是|吗[？?。]?$",
                " ", effective_query,
            ).strip()
        if not is_schedule_query:
            effective_query = re.sub(
                r"(?:明天|后天|今天|今晚|明早|昨晚|昨天|最近|近期|这周[一二三四五六日天]?|下周[一二三四五六日天]?|"
                r"周[一二三四五六日天]|早上|上午|中午|下午|晚上|傍晚|半夜|\d{1,2}点(?:半)?)",
                " ",
                effective_query,
            )
        raw_q_tokens = keywords(effective_query)
        q_tokens = {
            t for t in raw_q_tokens
            if t not in GENERIC_QUERY_TOKENS
            and t not in hint_tokens
            and t not in extra_generic
            and (len(t) >= 2 or t not in noisy_single_chars)
            and (is_schedule_query or t not in schedule_generic_bigrams)
        }
        vector_sims = self.memory._vector_similarities(
            effective_query, memory_ids=[row["memory_id"] for row in scoped_rows],
        ) if self.settings.memory_fusion_enabled and q_tokens else {}

        # 文档频率与词面相关性（仅在已通过范围过滤的子集内计算）
        import math

        doc_tokens_list: list[tuple[dict[str, Any], set[str]]] = []
        df: dict[str, int] = {}
        for row in scoped_rows:
            if purpose == "commitment_check" and row.get("semantic_type") != "EXPLICIT_COMMITMENT":
                continue
            raw_topic = str(row.get("topic_key") or "")
            topic_text = ""
            if raw_topic.startswith(("pref:", "topic:")):
                topic_text = raw_topic.split(":", 1)[1].replace("_", " ")
            clean_doc_text = str(row.get("content") or "")
            for prefix in ("群内多次独立讨论主题：", "该成员"):
                if clean_doc_text.startswith(prefix):
                    clean_doc_text = clean_doc_text[len(prefix):]
            toks = {
                t for t in keywords(clean_doc_text + " " + topic_text)
                if t not in GENERIC_QUERY_TOKENS
                and t not in extra_generic
                and (len(t) >= 2 or t not in noisy_single_chars)
            }
            doc_tokens_list.append((row, toks))
            for t in toks:
                df[t] = df.get(t, 0) + 1
        n_docs = max(1, len(doc_tokens_list))

        def token_weight(tok: str) -> float:
            idf_val = math.log((n_docs + 1) / (df.get(tok, 0) + 1)) + 1.0
            return (2.4 if len(tok) >= 2 else 0.55) * idf_val

        q_multi = {t for t in q_tokens if len(t) >= 2}
        q_chars = {t for t in q_tokens if len(t) == 1}
        q_norm = sum(token_weight(t) for t in q_tokens)

        preliminary: list[tuple[tuple[int, float], GroupMemoryHit]] = []
        for row, m_tokens in doc_tokens_list:
            m_multi = {t for t in m_tokens if len(t) >= 2}
            m_chars = {t for t in m_tokens if len(t) == 1}
            shared_multi = q_multi & m_multi
            shared_chars = q_chars & m_chars
            if shared_multi:
                overlap = sum(token_weight(t) for t in (shared_multi | shared_chars))
                m_norm = sum(token_weight(t) for t in m_tokens)
                denom = min(max(q_norm, 1.0), max(m_norm, 1.0), 8.5)
                relevance = clamp(overlap / denom)
            elif shared_chars and (len(query.strip()) <= 8 or len(shared_chars) >= 3):
                overlap = sum(token_weight(t) for t in shared_chars)
                denom = min(max(q_norm, 1.0), 5.0)
                relevance = clamp(overlap / denom)
            else:
                relevance = 0.0
            similarity = vector_sims.get(row["memory_id"], 0.0)
            if similarity >= 0.70:
                relevance = max(relevance, min(0.9, similarity))

            if (
                is_explicit_commitment_list
                and row["semantic_type"] == "EXPLICIT_COMMITMENT"
                and row.get("commitment_status") == "ACTIVE"
            ):
                relevance = max(relevance, round(0.40 + 0.60 * relevance, 4))

            if relevance < min_relevance:
                continue

            created_dt = self._parse(row.get("mem_created_at") or row["created_at"])
            age_days = max(0.0, (now_dt - created_dt).total_seconds() / 86400.0)
            # 约定不靠普通衰减决定失效；普通偏好与主题走候选 MFRS 评分
            if row["semantic_type"] == "EXPLICIT_COMMITMENT":
                base_retention = float(row.get("importance") or 0.70)
                reasons = ("explicit_commitment_active", f"commitment_status={row['commitment_status']}")
            else:
                bd = self.candidate_mfrs.score_parameters(
                    importance=float(row.get("importance") or 0.65),
                    age_days=age_days,
                    stability_multiplier=float(row.get("stability_multiplier") or 1.0),
                    helpful_uses=int(row.get("helpful_uses") or 0),
                )
                base_retention = bd.candidate_score
                reasons = (
                    f"decay={bd.retention_strength:.3f}",
                    f"helpful_boost={bd.helpful_boost:.3f}",
                )

            combined_score = round(clamp(0.55 * relevance + 0.45 * base_retention), 4)
            priority_tier = 0
            if is_schedule_query and row["semantic_type"] == "EXPLICIT_COMMITMENT" and row.get("commitment_status") == "ACTIVE":
                priority_tier = 1
                if row.get("due_at"):
                    hours_left = max(0.1, (self._parse(row["due_at"]) - now_dt).total_seconds() / 3600.0)
                    combined_score = round(clamp(combined_score + min(0.25, 6.0 / (hours_left + 6.0))), 4)

            hit = GroupMemoryHit(
                entry_id=row["entry_id"],
                memory_id=row["memory_id"],
                group_key=row["group_key"],
                member_key=row["member_key"],
                display_hint=row["display_hint"],
                content=row["content"],
                summary=row["summary"],
                semantic_type=row["semantic_type"],
                polarity=row["polarity"],
                disclosure_scope=row["disclosure_scope"],
                source_type=row["source_type"],
                valid=(row["status"] == "ACTIVE" and row["lifecycle"] == "ACTIVE"),
                commitment_status=row.get("commitment_status"),
                due_at=row.get("due_at"),
                version=int(row["version"]),
                score=combined_score,
                relevance=round(relevance, 4),
                helpful_uses=int(row.get("helpful_uses") or 0),
                reasons=reasons,
            )
            preliminary.append(((priority_tier, combined_score), hit))

        preliminary.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in preliminary[: max(1, int(limit))]]
