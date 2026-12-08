"""SQLite 持久化层与数据表定义（说明书 32、37 节）。

逻辑数据区通过表名前缀/用途区分：
- 主体核心：subject_identity / personality_*
- 普通记忆：memories / memory_relations / memory_reviews
- 私人保护：memories.protection_level / memory_permissions
- 梦境临时/特殊：dream_records / special_dream_memories / dream_echo_*
- 黑匣审计：blackbox_events / blackbox_checkpoints
- 配置与运行：runtime_flags / device_states / sync_records
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence


ACTIVE_MEMORY_HASH_PREDICATE = """
    content_hash IS NOT NULL
    AND lifecycle NOT IN ('DELETED', 'ARCHIVED')
    AND instr(COALESCE(tags, ''), '"scope:group_learning"') = 0
    AND instr(COALESCE(tags, ''), '"context:retracted"') = 0
"""
ACTIVE_MEMORY_HASH_INDEX_SQL = f"""
CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_active_content_hash
ON memories(subject_id, content_hash)
WHERE {ACTIVE_MEMORY_HASH_PREDICATE}
"""


def duplicate_active_memory_ids(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        f"""
        SELECT id FROM (
            SELECT id, ROW_NUMBER() OVER (
                PARTITION BY subject_id, content_hash
                ORDER BY created_at, id
            ) AS duplicate_rank
            FROM memories
            WHERE {ACTIVE_MEMORY_HASH_PREDICATE}
        ) WHERE duplicate_rank > 1
        """
    ).fetchall()
    return [row[0] for row in rows]


# 持久撤销墓碑只保存不透明材料/记忆 ID，不保存群号、正文或草稿。
# 材料行按 TTL 清除后，这些 ID 仍用于阻止旧备份恢复已撤销内容。
GROUP_MATERIAL_TOMBSTONE_SCHEMA = """
CREATE TABLE IF NOT EXISTS qq_group_material_tombstones (
    material_id TEXT PRIMARY KEY,
    memory_id TEXT
);

-- 策略水位只保存不透明群键和版本/开关状态，用于阻止旧备份降级或重新启用。
CREATE TABLE IF NOT EXISTS qq_group_policy_watermarks (
    group_key TEXT PRIMARY KEY,
    policy_version INTEGER NOT NULL CHECK (policy_version > 0),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    revoked_at TEXT,
    updated_at TEXT NOT NULL
);
"""

# 单独拆出，供旧备份恢复时补齐缺失表，而不必重建整个数据库。
QQ_GROUP_SCHEMA = """
-- QQ 群显式学习材料：与普通学习会话分离的预审隔离队列。
-- 不保存真实群/成员/消息 ID；群键与幂等键由桥接层派生后传入。
CREATE TABLE IF NOT EXISTS qq_group_policies (
    group_key TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    notice_version TEXT,
    notice_hash TEXT,
    announced_at TEXT,
    objection_until TEXT,
    withdrawal_route TEXT,
    admin_authorized_at TEXT,
    revoked_at TEXT,
    policy_version INTEGER NOT NULL DEFAULT 1,
    capture_mode TEXT NOT NULL DEFAULT 'EXPLICIT' CHECK (capture_mode = 'EXPLICIT'),
    input_ttl_seconds INTEGER NOT NULL DEFAULT 86400 CHECK (input_ttl_seconds > 0),
    draft_ttl_seconds INTEGER NOT NULL DEFAULT 604800 CHECK (draft_ttl_seconds > 0),
    task_ttl_seconds INTEGER NOT NULL DEFAULT 900 CHECK (task_ttl_seconds > 0),
    tombstone_ttl_seconds INTEGER NOT NULL DEFAULT 7776000 CHECK (tombstone_ttl_seconds > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qq_group_materials (
    id TEXT PRIMARY KEY,
    group_key TEXT NOT NULL REFERENCES qq_group_policies(group_key),
    source_token TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL UNIQUE,
    withdrawal_token_hash TEXT,
    content_digest TEXT NOT NULL,
    policy_version INTEGER NOT NULL,
    rule_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'RECEIVED', 'EXTRACTING', 'PENDING_REVIEW', 'APPROVED', 'REJECTED',
        'EXPIRED', 'WITHDRAWN', 'FAILED', 'REVOKED'
    )),
    version INTEGER NOT NULL DEFAULT 1,
    input_text TEXT,
    input_expires_at TEXT,
    draft_json TEXT,
    task_expires_at TEXT,
    expires_at TEXT,
    decided_at TEXT,
    decided_by TEXT,
    reason_code TEXT,
    memory_id TEXT,
    audit_event_id TEXT,
    failure_code TEXT,
    tombstone_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qq_group_materials_queue
    ON qq_group_materials(group_key, status, created_at);
CREATE INDEX IF NOT EXISTS idx_qq_group_materials_tombstone
    ON qq_group_materials(status, tombstone_expires_at);
""" + GROUP_MATERIAL_TOMBSTONE_SCHEMA

SCHEMA = """
PRAGMA secure_delete=ON;
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS subject_identity (
    subject_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    identity_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS personality_profiles (
    subject_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    l0 TEXT NOT NULL,
    l1 TEXT NOT NULL,
    l2 TEXT NOT NULL,
    l3 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (subject_id, version)
);

CREATE TABLE IF NOT EXISTS personality_changes (
    change_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    layer TEXT NOT NULL,
    key TEXT NOT NULL,
    old_value REAL,
    delta REAL,
    new_value REAL,
    reason TEXT,
    evidence TEXT,
    status TEXT NOT NULL,
    requires_review INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decision_note TEXT
);

CREATE TABLE IF NOT EXISTS emotion_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id TEXT NOT NULL,
    state_json TEXT NOT NULL,
    dominant TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emotion_history (
    event_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    delta_json TEXT NOT NULL,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    mem_type TEXT NOT NULL,
    content TEXT NOT NULL,
    summary TEXT,
    source_type TEXT NOT NULL,
    source_ref TEXT,
    confidence REAL NOT NULL DEFAULT 0.5,
    importance REAL NOT NULL DEFAULT 0.5,
    context_score REAL NOT NULL DEFAULT 0.5,
    stability REAL NOT NULL DEFAULT 0.5,
    personal REAL NOT NULL DEFAULT 0.5,
    emotion REAL NOT NULL DEFAULT 0.0,
    quality REAL NOT NULL DEFAULT 0.5,
    usage_score REAL NOT NULL DEFAULT 0.0,
    retention_strength REAL NOT NULL DEFAULT 1.0,
    stability_multiplier REAL NOT NULL DEFAULT 1.0,
    retention_score REAL NOT NULL DEFAULT 0.0,
    retrieval_score REAL NOT NULL DEFAULT 0.0,
    lifecycle TEXT NOT NULL DEFAULT 'ACTIVE',
    reinforcement INTEGER NOT NULL DEFAULT 0,
    protection_level TEXT NOT NULL DEFAULT 'normal',
    privacy_level TEXT NOT NULL DEFAULT 'normal',
    tags TEXT,
    content_hash TEXT,
    evidence TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    scene_domain TEXT NOT NULL DEFAULT 'daily' CHECK (scene_domain IN ('project','daily','shared')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_accessed_at TEXT,
    access_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(mem_type);
CREATE INDEX IF NOT EXISTS idx_memories_lifecycle ON memories(lifecycle);
CREATE INDEX IF NOT EXISTS idx_memories_created ON memories(created_at);

CREATE TABLE IF NOT EXISTS memory_relations (
    relation_id TEXT PRIMARY KEY,
    from_id TEXT NOT NULL,
    to_id TEXT NOT NULL,
    relation_type TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 0.5,
    created_at TEXT NOT NULL
);

-- 冲突检测结果元数据表（冲突检测与事实记忆分离原则）
-- 原则：冲突检测结果属于元数据，不属于事实记忆本体；
-- 未验证冲突状态为 PENDING（待核查），不直接认定为事实矛盾；
-- 解除或确认后同步更新 status 与相关记忆状态。
CREATE TABLE IF NOT EXISTS memory_conflicts (
    id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    source_memory_id TEXT NOT NULL,
    target_memory_id TEXT NOT NULL,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT,
    resolved_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_memory_conflicts_status ON memory_conflicts(status);
CREATE INDEX IF NOT EXISTS idx_memory_conflicts_source ON memory_conflicts(source_memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_conflicts_target ON memory_conflicts(target_memory_id);

-- 记忆修订历史（M03 版本管理：语义变更留存旧值、时间与依据）
-- 完整删除（MSM）路径不快照原文，仅记录变更事实，遵守删除语义。
CREATE TABLE IF NOT EXISTS memory_revisions (
    revision_id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    old_content TEXT,
    old_summary TEXT,
    old_confidence REAL,
    old_lifecycle TEXT,
    old_protection_level TEXT,
    reason TEXT,
    changed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_revisions_memory ON memory_revisions(memory_id);

-- 记忆向量表（向量检索：float32 紧凑 BLOB + 余弦相似度）
-- 模型字段记录嵌入来源，便于换模型后批量重建。
CREATE TABLE IF NOT EXISTS memory_vectors (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL UNIQUE,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_vectors_memory ON memory_vectors(memory_id);

CREATE TABLE IF NOT EXISTS memory_reviews (
    review_id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    interval_days INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    result TEXT
);

CREATE TABLE IF NOT EXISTS memory_lifecycle (
    event_id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    from_stage TEXT,
    to_stage TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_access_requests (
    request_id TEXT PRIMARY KEY,
    requester TEXT NOT NULL,
    requester_kind TEXT NOT NULL,
    purpose TEXT,
    target_ids TEXT,
    requested_level TEXT,
    scope TEXT,
    duration_hours REAL,
    created_at TEXT NOT NULL,
    decision TEXT,
    granted_level TEXT,
    reason TEXT,
    consent_id TEXT,
    audit_event_id TEXT
);

CREATE TABLE IF NOT EXISTS memory_permissions (
    consent_id TEXT PRIMARY KEY,
    request_id TEXT,
    granted_level TEXT NOT NULL,
    allowed_ids TEXT,
    scope TEXT,
    issued_at TEXT NOT NULL,
    expires_at TEXT,
    revoked INTEGER NOT NULL DEFAULT 0,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS memory_tombstones (
    memory_id TEXT PRIMARY KEY,
    deleted_at TEXT NOT NULL,
    reason TEXT,
    actor TEXT
);

CREATE TABLE IF NOT EXISTS memory_consent_revocations (
    consent_id TEXT PRIMARY KEY,
    revoked_at TEXT NOT NULL,
    actor TEXT
);

CREATE TABLE IF NOT EXISTS resource_grants (
    grant_id TEXT PRIMARY KEY,
    resource TEXT NOT NULL,
    scope TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    granted_by TEXT NOT NULL,
    revoked_at TEXT,
    used_by TEXT
);

CREATE TABLE IF NOT EXISTS memory_deletion_requests (
    request_id TEXT PRIMARY KEY,
    requester TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    decision TEXT,
    evaluation TEXT,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS blackbox_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    summary TEXT,
    decision TEXT,
    risk TEXT,
    rule_version TEXT,
    evidence_refs TEXT,
    result TEXT,
    payload_encrypted TEXT,
    payload_hash TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blackbox_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    chain_hash TEXT NOT NULL,
    signature TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS goals (
    goal_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    value_score REAL NOT NULL DEFAULT 0.5,
    risk_score REAL NOT NULL DEFAULT 0.5,
    requires_payment INTEGER NOT NULL DEFAULT 0,
    plan TEXT,
    progress REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    goal_id TEXT,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 学习环：好奇队列（知识缺口候选；防循环见 learning/curiosity.py）
CREATE TABLE IF NOT EXISTS curiosity_queue (
    item_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    priority REAL NOT NULL DEFAULT 0.5,
    attempts INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 学习环：学习会话（阶段 2，见 learning/session.py）
-- 每个立项的学习目标 → 一个 session；跟踪方法执行、验证进度、预算与暂停/放弃
CREATE TABLE IF NOT EXISTS learning_sessions (
    session_id TEXT PRIMARY KEY,
    goal_id TEXT,                      -- 对应 goals.goal_id，可空（独立学习）
    item_id TEXT,                      -- 对应 curiosity_queue.item_id
    topic TEXT NOT NULL,
    method TEXT,                       -- 用了什么方法：USER_ASKED / MEMORY_INFER / MODEL_INFER / EXTERNAL
    knowledge TEXT,                    -- 学到的知识原文（阶段 1 结束时写入）
    memory_id TEXT,                    -- 入库后的记忆 id
    source_type TEXT,                  -- HYPOTHESIS / SYSTEM_INFERENCE / USER_PROVIDED / EXTERNAL_VERIFIED
    confidence REAL NOT NULL DEFAULT 0.3,
    stage TEXT NOT NULL DEFAULT 'INIT', -- INIT → LEARNED → CONSISTENCY → RETELL → APPLICATION → DONE
    verification_count INTEGER NOT NULL DEFAULT 0, -- 已通过的验证级数 0-3
    consistency_pass INTEGER,          -- 0/1/NULL：一致性是否通过
    retell_pass INTEGER,               -- 0/1/NULL：可复述是否通过
    application_pass INTEGER,          -- 0/1/NULL：应用验证是否通过
    fail_count INTEGER NOT NULL DEFAULT 0, -- 连续验证失败次数，≥2 自动暂停
    total_attempts INTEGER NOT NULL DEFAULT 0,
    external_calls INTEGER NOT NULL DEFAULT 0,
    budget_attempts INTEGER NOT NULL DEFAULT 3,   -- 单目标最大尝试轮次
    budget_external INTEGER NOT NULL DEFAULT 2,   -- 单目标外部调用上限
    status TEXT NOT NULL DEFAULT 'ACTIVE', -- ACTIVE / PAUSED / DONE / ABANDONED
    pause_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_learning_sessions_status ON learning_sessions(status);
CREATE INDEX IF NOT EXISTS idx_learning_sessions_goal ON learning_sessions(goal_id);

CREATE TABLE IF NOT EXISTS judgment_records (
    judgment_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    recommendation TEXT NOT NULL,
    risk TEXT NOT NULL,
    reasons TEXT,
    blocking INTEGER NOT NULL DEFAULT 0,
    requires_subject_decision INTEGER NOT NULL DEFAULT 0,
    rule_version TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sleep_sessions (
    session_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    planned_minutes INTEGER,
    end_reason TEXT,
    final_state TEXT,
    interruption INTEGER NOT NULL DEFAULT 0,
    summary TEXT
);

CREATE TABLE IF NOT EXISTS sleep_states (
    state_id TEXT PRIMARY KEY,
    session_id TEXT,
    sleep_state TEXT NOT NULL,
    runtime_state TEXT NOT NULL,
    resource_state TEXT NOT NULL,
    connectivity_state TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sleep_events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT,
    event_type TEXT NOT NULL,
    level TEXT,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dream_records (
    dream_id TEXT PRIMARY KEY,
    session_id TEXT,
    content_encrypted TEXT,
    summary TEXT,
    privacy_level TEXT NOT NULL,
    nature TEXT,
    source_tags TEXT,
    created_at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dream_candidates (
    candidate_id TEXT PRIMARY KEY,
    dream_id TEXT NOT NULL,
    scores TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'CANDIDATE'
);

CREATE TABLE IF NOT EXISTS special_dream_memories (
    special_id TEXT PRIMARY KEY,
    dream_id TEXT NOT NULL,
    memory_id TEXT,
    retention_mode TEXT NOT NULL,
    privacy_level TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dream_retention_decisions (
    decision_id TEXT PRIMARY KEY,
    dream_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dream_echo_sessions (
    echo_id TEXT PRIMARY KEY,
    dream_id TEXT NOT NULL,
    session_id TEXT,
    strength REAL NOT NULL DEFAULT 1.0,
    half_life_hours REAL NOT NULL DEFAULT 18.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
);

CREATE TABLE IF NOT EXISTS dream_echo_preservation (
    preservation_id TEXT PRIMARY KEY,
    echo_id TEXT NOT NULL,
    fragments TEXT NOT NULL,
    mode TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TABLE IF NOT EXISTS dream_character_states (
    character_id TEXT PRIMARY KEY,
    dream_id TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT,
    relationship TEXT,
    simulated_memory TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dream_source_links (
    link_id TEXT PRIMARY KEY,
    content_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    real_ref TEXT,
    dream_ref TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_states (
    device_id TEXT PRIMARY KEY,
    device_name TEXT,
    identity_hash TEXT,
    last_seen TEXT,
    status TEXT
);

CREATE TABLE IF NOT EXISTS sync_records (
    sync_id TEXT PRIMARY KEY,
    state_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    content TEXT,
    sync_status TEXT NOT NULL,
    conflict_group TEXT,
    created_at TEXT NOT NULL
);

-- 主动交流行为审计（手册 8.4/8.5：队列与审计——含被抑制的提议留痕）
CREATE TABLE IF NOT EXISTS proactive_actions (
    action_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',
    decision TEXT,
    created_at TEXT NOT NULL,
    executed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_proactive_actions_status
    ON proactive_actions(subject_id, status);

CREATE TABLE IF NOT EXISTS permission_tokens (
    token_id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    scope TEXT NOT NULL,
    level TEXT,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    max_uses INTEGER NOT NULL DEFAULT 1,
    uses INTEGER NOT NULL DEFAULT 0,
    revoked INTEGER NOT NULL DEFAULT 0,
    emergency INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_records (
    conversation_id TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sleep_pending_messages (
    record_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    text TEXT NOT NULL,
    priority TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    correction_target TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subject_decisions (
    decision_id TEXT PRIMARY KEY,
    decision_type TEXT NOT NULL,
    request_id TEXT,
    choice TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ais_baselines (
    baseline_id TEXT PRIMARY KEY,
    identity_hash TEXT NOT NULL,
    personality_hash TEXT NOT NULL,
    memory_hash TEXT NOT NULL,
    permission_hash TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ais_checks (
    check_id TEXT PRIMARY KEY,
    result TEXT NOT NULL,
    mismatches TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runtime_flags (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS update_requests (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence TEXT NOT NULL,
    acceptance TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED',
    reject_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_update_requests_status
    ON update_requests(status, created_at);
CREATE INDEX IF NOT EXISTS idx_update_requests_created
    ON update_requests(created_at);

CREATE TABLE IF NOT EXISTS update_runs (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    branch_or_dir TEXT,
    model_name TEXT,
    patch_path TEXT,
    test_result TEXT,
    review_result TEXT,
    report_path TEXT,
    release_result TEXT,
    status TEXT NOT NULL,
    FOREIGN KEY (request_id) REFERENCES update_requests(id)
);
CREATE INDEX IF NOT EXISTS idx_update_runs_request
    ON update_runs(request_id, started_at);
""" + QQ_GROUP_SCHEMA


def migrate_goal_columns(connection: sqlite3.Connection) -> None:
    columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(goals)")
    }
    if "user_authorized" not in columns:
        connection.execute(
            "ALTER TABLE goals ADD COLUMN user_authorized INTEGER NOT NULL DEFAULT 0"
        )
    if "authorized_at" not in columns:
        connection.execute("ALTER TABLE goals ADD COLUMN authorized_at TEXT")
    if "execution_grant_id" not in columns:
        connection.execute("ALTER TABLE goals ADD COLUMN execution_grant_id TEXT")
    if "execution_lease_owner" not in columns:
        connection.execute("ALTER TABLE goals ADD COLUMN execution_lease_owner TEXT")
    if "execution_lease_until" not in columns:
        connection.execute("ALTER TABLE goals ADD COLUMN execution_lease_until TEXT")


def migrate_schema(connection: sqlite3.Connection, database_path: str) -> None:
    connection.executescript(SCHEMA)
    connection.execute("BEGIN IMMEDIATE")
    try:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(memories)")
        }
        if "evidence" not in columns:
            connection.execute("ALTER TABLE memories ADD COLUMN evidence TEXT")
        if "version" not in columns:
            connection.execute(
                "ALTER TABLE memories ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
            )
        if "scene_domain" not in columns:
            connection.execute(
                "ALTER TABLE memories ADD COLUMN scene_domain TEXT NOT NULL DEFAULT 'daily' "
                "CHECK (scene_domain IN ('project','daily','shared'))"
            )
        run_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(update_runs)")
        }
        if "release_result" not in run_columns:
            connection.execute("ALTER TABLE update_runs ADD COLUMN release_result TEXT")
        migrate_goal_columns(connection)
        group_tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if {
            "qq_group_materials", "qq_group_material_tombstones"
        }.issubset(group_tables):
            connection.execute(
                """
                INSERT OR IGNORE INTO qq_group_material_tombstones
                (material_id, memory_id)
                SELECT id, memory_id FROM qq_group_materials
                WHERE status IN ('REJECTED', 'EXPIRED', 'WITHDRAWN', 'FAILED', 'REVOKED')
                """
            )
        if {"qq_group_policies", "qq_group_policy_watermarks"}.issubset(group_tables):
            connection.execute(
                """
                INSERT OR IGNORE INTO qq_group_policy_watermarks
                (group_key, policy_version, enabled, revoked_at, updated_at)
                SELECT group_key, policy_version, enabled, revoked_at, updated_at
                FROM qq_group_policies
                """
            )
        connection.execute(
            "INSERT OR IGNORE INTO memory_tombstones (memory_id, deleted_at) "
            "SELECT id, updated_at FROM memories WHERE lifecycle = 'DELETED'"
        )
        connection.execute(
            "INSERT OR IGNORE INTO memory_consent_revocations (consent_id, revoked_at) "
            "SELECT consent_id, COALESCE(revoked_at, issued_at) FROM memory_permissions WHERE revoked = 1"
        )
        index_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_memories_active_content_hash'"
        ).fetchone()
        if not index_exists:
            duplicate_ids = duplicate_active_memory_ids(connection)
            if duplicate_ids:
                raise RuntimeError(
                    "检测到未清理的重复活动记忆；请先运行 "
                    f"python scripts/dedupe_memories.py --db {database_path!r} --apply"
                )
            connection.execute(ACTIVE_MEMORY_HASH_INDEX_SQL)
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


class Database:
    """线程安全的 SQLite 封装。"""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._after_unlock: list[Callable[[], None]] | None = None
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None, timeout=15.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self.init_schema()

    def init_schema(self) -> None:
        with self._lock:
            migrate_schema(self._conn, self.path)

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params or [])

    def executemany(
        self, sql: str, seq: Sequence[Sequence[Any]]
    ) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.executemany(sql, seq)

    def query(self, sql: str, params: Sequence[Any] | None = None) -> list[sqlite3.Row]:
        with self._lock:
            cursor = self._conn.execute(sql, params or [])
            return cursor.fetchall()

    def query_one(
        self, sql: str, params: Sequence[Any] | None = None
    ) -> sqlite3.Row | None:
        with self._lock:
            cursor = self._conn.execute(sql, params or [])
            return cursor.fetchone()

    @contextmanager
    def locked(self) -> Iterator[None]:
        callbacks = None
        try:
            with self._lock:
                if self._after_unlock is not None:
                    yield
                    return
                callbacks = self._after_unlock = []
                try:
                    yield
                finally:
                    self._after_unlock = None
        finally:
            if callbacks is not None:
                for callback in callbacks:
                    callback()

    def after_unlock(self, callback: Callable[[], None]) -> None:
        """Defer work until the outer DB guard exits. Rolled back writes discard it."""
        with self._lock:
            if self._after_unlock is not None:
                self._after_unlock.append(callback)
                return
        callback()

    @contextmanager
    def exclusive(
        self, *, finalize: Callable[[], None] | None = None,
        disable_foreign_keys: bool = False,
    ) -> Iterator[None]:
        with self.locked():
            if self._conn.in_transaction:
                raise RuntimeError("当前数据库存在未完成事务，不能获取独占恢复锁")
            callbacks = self._after_unlock
            callback_start = len(callbacks)
            if disable_foreign_keys:
                self._conn.execute("PRAGMA foreign_keys = OFF")
            try:
                self._conn.execute("BEGIN EXCLUSIVE")
                try:
                    try:
                        yield
                    except BaseException:
                        del callbacks[callback_start:]
                        self._conn.execute("ROLLBACK")
                        raise
                    else:
                        try:
                            self._conn.execute("COMMIT")
                        except BaseException:
                            del callbacks[callback_start:]
                            try:
                                self._conn.execute("ROLLBACK")
                            except sqlite3.Error:
                                pass
                            raise
                finally:
                    if finalize is not None:
                        finalize()
            finally:
                if disable_foreign_keys:
                    self._conn.execute("PRAGMA foreign_keys = ON")

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        with self.locked():
            callbacks = self._after_unlock
            callback_start = len(callbacks)
            nested = self._conn.in_transaction
            self._conn.execute(
                "SAVEPOINT elysia_nested" if nested else "BEGIN IMMEDIATE" if immediate else "BEGIN"
            )
            try:
                yield self._conn
            except BaseException:
                del callbacks[callback_start:]
                if nested:
                    self._conn.execute("ROLLBACK TO elysia_nested")
                    self._conn.execute("RELEASE elysia_nested")
                else:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                try:
                    self._conn.execute("RELEASE elysia_nested" if nested else "COMMIT")
                except BaseException:
                    del callbacks[callback_start:]
                    try:
                        if nested:
                            self._conn.execute("ROLLBACK TO elysia_nested")
                            self._conn.execute("RELEASE elysia_nested")
                        else:
                            self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise

    def _attach_restore_source(self, source_path: Path) -> None:
        self._conn.execute(
            "ATTACH DATABASE ? AS restore_source", (str(source_path),)
        )

    def _copy_restore_source(self) -> None:
        tables = [
            row["name"] for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
            )
        ]
        source_tables = {
            row["name"] for row in self._conn.execute(
                "SELECT name FROM restore_source.sqlite_master WHERE type = 'table'"
            )
        }
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            self._conn.execute(f"DELETE FROM main.{quoted}")
            if table not in source_tables:
                continue
            main_cols = [
                row["name"] for row in self._conn.execute(
                    f"PRAGMA main.table_info({quoted})"
                )
            ]
            source_col_set = {
                row["name"] for row in self._conn.execute(
                    f"PRAGMA restore_source.table_info({quoted})"
                )
            }
            columns = [col for col in main_cols if col in source_col_set]
            if not columns:
                continue
            column_list = ", ".join(
                '"' + column.replace('"', '""') + '"' for column in columns
            )
            self._conn.execute(
                f"INSERT INTO main.{quoted} ({column_list}) "
                f"SELECT {column_list} FROM restore_source.{quoted}"
            )
        sequence_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'sqlite_sequence'"
        ).fetchone()
        if sequence_exists:
            self._conn.execute("DELETE FROM sqlite_sequence")
            if "sqlite_sequence" in source_tables:
                self._conn.execute(
                    "INSERT INTO sqlite_sequence SELECT * "
                    "FROM restore_source.sqlite_sequence"
                )
        if self._conn.execute("PRAGMA foreign_key_check").fetchall():
            raise sqlite3.IntegrityError("恢复后外键校验失败")
        self._conn.execute("PRAGMA secure_delete = ON")

    def _detach_restore_source(self) -> None:
        self._conn.execute("DETACH DATABASE restore_source")

    def restore_from(self, source: Path | str) -> None:
        source_path = Path(source)
        if not source_path.exists():
            raise FileNotFoundError(source_path)
        attached = False

        def finalize() -> None:
            if attached:
                self._detach_restore_source()

        with self.exclusive(finalize=finalize, disable_foreign_keys=True):
            self._attach_restore_source(source_path)
            attached = True
            self._copy_restore_source()

    def backup_to(self, destination: Path | str) -> None:
        dest_path = Path(destination)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(dest_path))
            try:
                self._conn.backup(target)
            finally:
                target.close()

    def checkpoint(self) -> None:
        with self._lock:
            if not self._conn.in_transaction:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None
