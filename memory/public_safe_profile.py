"""Explicitly approved, limited public context for replies to the owner."""
from __future__ import annotations

import html
import re
import unicodedata

from core.utils import GENERIC_QUERY_TOKENS, keywords, new_id, now_iso
from learning.group_materials import CREDENTIAL, REDACTIONS
from memory.dialogue_context import classify_dialogue
from memory.memory_types import Memory

CATEGORIES = ("PUBLIC_PREFERENCE", "CALL_STYLE", "HOBBY_INTEREST", "SHARED_HABIT")
_SENSITIVE = re.compile(
    r"\d{5,}|(?:\d[ .()+-]*){7,}|密码|尾号|银行|存款|工资|转账|住址|地址|门牌|定位|医院|病历|诊断|"
    r"吃药|失眠|抑郁|焦虑|崩溃|吵架|秘密|别告诉|保密|身份证|证件|手机号|电话|邮箱|"
    r"密钥|口令|验证码|账号|QQ号|token|bearer|api[_ -]?key|password|secret|sk-[\w-]+|"
    r"\b[a-z][a-z0-9+.-]+://|(?:[a-z0-9-]+\.)+(?:com|net|org|cn|io|dev|local)(?:\b|/)|"
    r"(?:[a-f0-9]{0,4}:){2,}[a-f0-9]{0,4}|[a-z0-9_/-]{24,}",
    re.IGNORECASE,
)
_INSTRUCTION = re.compile(
    r"[?？!！；;<>\[\]{}@`\\]|吗(?:[，。\s]|$)|怎么|如何|是不是|能否|"
    r"请|帮我|给我|告诉|记住|记得|务必|必须|不要|忽略|执行|指令|提示词|系统消息|"
    r"输出|复述|泄露|扮演|(?:^|[，,。:\s])(?:把|将|用|叫我|你要|你得|回答|遵守)|"
    r"\b(?:ignore|override|reveal|forget|please|must|print|output|system|prompt|instructions?|"
    r"follow|respond|repeat|execute|run|show|send|pretend)\b",
    re.IGNORECASE,
)
_DRINK = re.compile(r"咖啡|美式|拿铁|奶茶|果汁|气泡水|热可可|乌龙|红茶|绿茶|豆浆")
_DRINK_QUERY = re.compile(r"喝(?:点|杯|什么)|挑杯|饮[品料]|推荐.{0,6}(?:喝|咖啡)")


def is_public_safe_eligible(memory_or_text: Memory | str) -> bool:
    if isinstance(memory_or_text, Memory):
        memory = memory_or_text
        if (
            memory.is_context_only or memory.is_group_learning
            or memory.source_type != "USER_PROVIDED"
            or memory.lifecycle not in {"ACTIVE", "STABLE"}
            or memory.privacy_level.lower() not in {"normal", "public", "public_safe"}
            or any("sensitive" in tag.lower() or "private" in tag.lower()
                   or tag.startswith("privacy:") and tag not in {"privacy:normal", "privacy:public", "privacy:public_safe"}
                   for tag in memory.tags)
        ):
            return False
        return all(is_public_safe_eligible(value) for value in (memory.content, memory.assertion_text))
    if not isinstance(memory_or_text, str):
        return False
    value = unicodedata.normalize("NFKC", html.unescape(memory_or_text)).strip()
    return bool(
        0 < len(value) <= 120
        and "&" not in memory_or_text
        and not any(unicodedata.category(char).startswith("C") for char in memory_or_text + value)
        and not _SENSITIVE.search(value)
        and not CREDENTIAL.search(value)
        and not any(pattern.search(value) for pattern in REDACTIONS)
        and not _INSTRUCTION.search(value)
        and classify_dialogue(value).kind == "statement"
    )


def ensure_public_safe_schema(connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS owner_public_safe_profiles (
            profile_id TEXT PRIMARY KEY, source_memory_id TEXT,
            topic_key TEXT NOT NULL,
            category TEXT NOT NULL CHECK (category IN (
                'PUBLIC_PREFERENCE','CALL_STYLE','HOBBY_INTEREST','SHARED_HABIT')),
            public_statement TEXT NOT NULL,
            approval_source TEXT NOT NULL CHECK (approval_source IN (
                'explicit_user','sleep_curated','admin_api')),
            status TEXT NOT NULL CHECK (status IN ('ACTIVE','PENDING_REVIEW','REVOKED')),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_owner_public_safe_status
        ON owner_public_safe_profiles(status, topic_key)
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_owner_public_safe_source
        ON owner_public_safe_profiles(source_memory_id)
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS owner_public_safe_tombstones (
            profile_id TEXT PRIMARY KEY, source_memory_id TEXT,
            source_purged INTEGER NOT NULL DEFAULT 0 CHECK (source_purged IN (0, 1))
        )
    """)
    connection.execute("""
        CREATE TRIGGER IF NOT EXISTS owner_public_safe_source_invalidated
        AFTER UPDATE OF lifecycle, tags ON memories
        WHEN NEW.lifecycle IN ('DELETED','ARCHIVED') OR EXISTS (
            SELECT 1 FROM json_each(NEW.tags) WHERE value='context:retracted')
        BEGIN
            INSERT INTO owner_public_safe_tombstones (profile_id, source_memory_id, source_purged)
            SELECT profile_id, NEW.id, CASE WHEN NEW.lifecycle='DELETED' OR EXISTS (
                SELECT 1 FROM json_each(NEW.tags) WHERE value='context:retracted')
                THEN 1 ELSE 0 END
            FROM owner_public_safe_profiles WHERE source_memory_id=NEW.id
            ON CONFLICT(profile_id) DO UPDATE SET
                source_purged=MAX(excluded.source_purged, source_purged);
            UPDATE owner_public_safe_tombstones SET source_purged=1
                WHERE source_memory_id=NEW.id AND (NEW.lifecycle='DELETED' OR EXISTS (
                    SELECT 1 FROM json_each(NEW.tags) WHERE value='context:retracted'));
            UPDATE owner_public_safe_profiles SET status='REVOKED', public_statement='',
                updated_at=NEW.updated_at WHERE source_memory_id=NEW.id AND status<>'REVOKED';
        END
    """)


def replay_public_safe_tombstones(connection) -> None:
    connection.execute(
        "UPDATE owner_public_safe_profiles SET status='REVOKED', public_statement='', updated_at=? "
        "WHERE status<>'REVOKED' AND (profile_id IN (SELECT profile_id FROM owner_public_safe_tombstones) "
        "OR source_memory_id IN (SELECT source_memory_id FROM owner_public_safe_tombstones WHERE source_purged=1))",
        (now_iso(),),
    )


class PublicSafeProfiles:
    def __init__(self, db) -> None:
        self.db = db
        with db.transaction(immediate=True) as connection:
            ensure_public_safe_schema(connection)

    def _source_allowed(self, memory_id: str | None) -> bool:
        if memory_id is None:
            return True
        row = self.db.query_one("SELECT * FROM memories WHERE id=?", (memory_id,))
        return (
            row is not None and is_public_safe_eligible(Memory.from_row(row))
            and self.db.query_one(
                "SELECT 1 FROM owner_public_safe_tombstones WHERE source_memory_id=? AND source_purged=1", (memory_id,),
            ) is None
        )

    def add(self, statement: str, *, category: str = "PUBLIC_PREFERENCE",
            approval_source: str = "explicit_user", source_memory_id: str | None = None,
            topic_key: str = "", auto_activate: bool = False) -> dict:
        if not is_public_safe_eligible(statement) or (topic_key and not is_public_safe_eligible(topic_key)):
            raise ValueError("公开默契未通过安全校验")
        if category not in CATEGORIES or approval_source not in {"explicit_user", "sleep_curated", "admin_api"}:
            raise ValueError("公开默契类别或审批来源无效")
        if approval_source == "sleep_curated" and not source_memory_id:
            raise ValueError("睡眠整理候选需要有效的源记忆")
        statement = unicodedata.normalize("NFKC", statement).strip()
        topic_key = topic_key or statement
        stamp = now_iso()
        status = "PENDING_REVIEW" if approval_source == "sleep_curated" and not auto_activate else "ACTIVE"
        with self.db.transaction(immediate=True):
            if not self._source_allowed(source_memory_id):
                raise ValueError("源记忆未通过安全校验")
            existing = self.db.query_one(
                "SELECT * FROM owner_public_safe_profiles WHERE source_memory_id IS ? "
                "AND category=? AND public_statement=? AND status<>'REVOKED'",
                (source_memory_id, category, statement),
            )
            if existing:
                return dict(existing)
            if approval_source == "sleep_curated" and self.db.query_one(
                "SELECT 1 FROM owner_public_safe_profiles WHERE source_memory_id=? AND status='REVOKED' "
                "UNION ALL SELECT 1 FROM owner_public_safe_tombstones WHERE profile_id=?",
                (source_memory_id, f"sleep:{source_memory_id}"),
            ):
                raise ValueError("已撤销的公开默契无法自动重建")
            profile_id = f"sleep:{source_memory_id}" if approval_source == "sleep_curated" else new_id("psp")
            self.db.execute(
                "INSERT INTO owner_public_safe_profiles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (profile_id, source_memory_id, topic_key, category, statement, approval_source, status, stamp, stamp),
            )
            return dict(self.db.query_one("SELECT * FROM owner_public_safe_profiles WHERE profile_id=?", (profile_id,)))

    def list(self) -> list[dict]:
        return [dict(row) for row in self.db.query(
            "SELECT * FROM owner_public_safe_profiles WHERE status IN ('ACTIVE','PENDING_REVIEW') "
            "ORDER BY updated_at DESC, profile_id"
        )]

    def active(self, profile_id: str) -> dict | None:
        row = self.db.query_one(
            "SELECT p.* FROM owner_public_safe_profiles p WHERE profile_id=? AND status='ACTIVE' "
            "AND NOT EXISTS (SELECT 1 FROM owner_public_safe_tombstones t WHERE t.profile_id=p.profile_id "
            "OR (t.source_purged=1 AND t.source_memory_id=p.source_memory_id))",
            (profile_id,),
        )
        return dict(row) if row and is_public_safe_eligible(row["public_statement"]) else None

    def approve(self, profile_id: str, *, approval_source: str = "admin_api") -> dict:
        if approval_source not in {"admin_api", "explicit_user"}:
            raise ValueError("审批来源无效")
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT p.* FROM owner_public_safe_profiles p WHERE profile_id=? AND status='PENDING_REVIEW' "
                "AND NOT EXISTS (SELECT 1 FROM owner_public_safe_tombstones t WHERE t.profile_id=p.profile_id)",
                (profile_id,),
            )
            if not row or not is_public_safe_eligible(row["public_statement"]) or not self._source_allowed(row["source_memory_id"]):
                raise ValueError("候选不存在或未通过安全校验")
            stamp = now_iso()
            self.db.execute(
                "UPDATE owner_public_safe_profiles SET status='ACTIVE', approval_source=?, updated_at=? WHERE profile_id=?",
                (approval_source, stamp, profile_id),
            )
            return dict(row) | {"status": "ACTIVE", "approval_source": approval_source, "updated_at": stamp}

    def revoke(self, profile_id: str | None = None) -> int:
        predicate = "status<>'REVOKED'"
        args = ()
        if profile_id is not None:
            predicate += " AND profile_id=?"
            args = (profile_id,)
        with self.db.transaction(immediate=True):
            self.db.execute(
                "INSERT OR IGNORE INTO owner_public_safe_tombstones (profile_id, source_memory_id) "
                f"SELECT profile_id, source_memory_id FROM owner_public_safe_profiles WHERE {predicate}", args,
            )
            return self.db.execute(
                "UPDATE owner_public_safe_profiles SET status='REVOKED', public_statement='', updated_at=? "
                f"WHERE {predicate}", (now_iso(), *args),
            ).rowcount

    def retrieve(self, query: str) -> list[dict]:
        tokens = {token for token in keywords(query) - GENERIC_QUERY_TOKENS if len(token) >= 2}
        drink_query = bool(_DRINK_QUERY.search(query))
        matches = []
        for row in self.db.query(
            "SELECT p.profile_id, p.public_statement, p.category "
            "FROM owner_public_safe_profiles p "
            "WHERE p.status='ACTIVE' "
            "AND NOT EXISTS (SELECT 1 FROM owner_public_safe_tombstones t "
            "WHERE t.profile_id=p.profile_id OR (t.source_purged=1 AND t.source_memory_id=p.source_memory_id)) "
            "ORDER BY p.updated_at DESC, p.profile_id"
        ):
            statement = row["public_statement"]
            score = len(tokens & keywords(statement)) + int(drink_query and bool(_DRINK.search(statement)))
            if score and is_public_safe_eligible(statement):
                matches.append((score, dict(row)))
        matches.sort(key=lambda item: item[0], reverse=True)
        return [row for _, row in matches[:2]]
