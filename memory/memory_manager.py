"""记忆与学习系统（说明书 8 节）。

实现六类记忆、来源校验、写入、检索、关联、强化、复查、衰减、
生命周期、归档、整合、删除传播与梦境接口。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable

from config.settings import Settings
from language.contracts import MemoryReranker, RerankScore, RetrievalCandidate
from core.utils import (
    clamp,
    contains_any,
    contradict_by_negation,
    json_dumps,
    keywords,
    new_id,
    now_iso,
    truncate,
    is_conflict_assertion_candidate,
)
from storage.encryption import content_hash
from model.embedding_client import (
    cosine_similarity,
    pack_vector,
    unpack_vector,
)
from memory.memory_types import (
    GROUP_LEARNING_SCOPE,
    Lifecycle,
    Memory,
    MemoryCandidate,
    MemoryType,
    ProtectionLevel,
    RetrievedMemory,
    SourceType,
)
from memory.scene_recall import DOMAINS, scene_for
from mfrs.retention_engine import (
    LifecycleManager,
    ReinforcementPolicy,
    RetrievalScorer,
    RetentionEngine,
    ReviewScheduler,
    record_lifecycle_event,
)
from storage.database import Database

SOURCE_TRUST: dict[str, float] = {
    SourceType.REPORTED.value: 0.30,
    SourceType.USER_PROVIDED.value: 0.60,
    SourceType.EXTERNAL_VERIFIED.value: 0.90,
    SourceType.SYSTEM_INFERENCE.value: 0.50,
    SourceType.HYPOTHESIS.value: 0.30,
    SourceType.DREAM.value: 0.40,
    SourceType.MIXED_SOURCE.value: 0.20,
    SourceType.UNKNOWN.value: 0.10,
}


class MemorySourceValidator:
    """来源与可信度管理：重要信息必须保留来源类别。"""

    def validate(
        self, source_type: str, confidence: float, source_ref: str | None,
        verified: bool,
    ) -> tuple[str, float, list[str], list[str]]:
        tags: list[str] = []
        notes: list[str] = []
        resolved_source = source_type
        if source_type == SourceType.EXTERNAL_VERIFIED.value and not source_ref:
            resolved_source = SourceType.SYSTEM_INFERENCE.value
            notes.append("声称外部验证但缺少来源引用，已降级为系统推断")
            tags.append("source_downgraded")
        if verified and resolved_source not in {
            SourceType.EXTERNAL_VERIFIED.value,
            SourceType.USER_PROVIDED.value,
        }:
            notes.append("非外部来源不能仅靠模型自信标记为已验证")
            tags.append("verification_note")
        base = SOURCE_TRUST.get(resolved_source, 0.3)
        resolved_confidence = clamp((base + clamp(confidence)) / 2)
        return resolved_source, resolved_confidence, tags, notes


class StaleMemoryWriteError(RuntimeError):
    """The source lifecycle or version changed before a derived write."""


class MemoryManager:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        subject_id: str = "elysia",
        audit: Callable[..., Any] | None = None,
        embedding_manager: Any = None,
        reranker: MemoryReranker | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.subject_id = subject_id
        self.retention = RetentionEngine(settings.memory_half_life_days)
        self.lifecycle = LifecycleManager(self.retention)
        self.scorer = RetrievalScorer(self.retention)
        self.reviews = ReviewScheduler()
        self.validator = MemorySourceValidator()
        self.audit = audit
        self.emotion_bridge = None
        # 向量检索（可插拔）：远程嵌入优先，未配置或失败时本地降级
        self.embeddings = embedding_manager
        self.embedding_failure_count = 0
        self.reranker = reranker

    # ---------- 向量检索 ----------
    def _store_vector(self, memory_id: str, text: str, *, expected_version: int | None = None) -> None:
        if self.embeddings is None:
            return
        if expected_version is None:
            row = self.db.query_one("SELECT version FROM memories WHERE id = ?", (memory_id,))
            if row is None:
                return
            expected_version = row["version"]
        self.db.after_unlock(lambda: self._embed_vector(memory_id, text, expected_version))

    def _embed_vector(self, memory_id: str, text: str, expected_version: int) -> None:
        eligible = "id = ? AND lifecycle = 'ACTIVE' AND version = ? AND content = ? AND privacy_level <> 'D3'"
        identity = (memory_id, expected_version, text)
        try:
            if self.db.query_one(f"SELECT 1 FROM memories WHERE {eligible}", identity) is None:
                return
            result = self.embeddings.embed([text])[0]
            if not result.vector:
                return
            with self.db.transaction(immediate=True):
                self.db.execute(
                    "INSERT INTO memory_vectors (id, memory_id, dim, vector, model, created_at) "
                    "SELECT ?, id, ?, ?, ?, ? FROM memories "
                    f"WHERE {eligible} "
                    "ON CONFLICT(memory_id) DO UPDATE SET "
                    "dim = excluded.dim, vector = excluded.vector, "
                    "model = excluded.model, created_at = excluded.created_at",
                    (
                        new_id("vec"), len(result.vector), pack_vector(result.vector),
                        result.model, now_iso(), *identity,
                    ),
                )
        except Exception as exc:
            self.embedding_failure_count += 1
            count = self.embedding_failure_count
            if count == 1 or count % 100 == 0:
                logging.getLogger(__name__).warning(
                    "记忆向量写入失败 count=%d error=%s", count, type(exc).__name__
                )

    def _vector_similarities(self, query: str, *, memory_ids: list[str] | None = None,
                             propagate_error: bool = False, recall_metrics: dict | None = None) -> dict[str, float]:
        """查询向量与许可候选的余弦相似度；省略候选时保留原有全库路径。"""
        if self.embeddings is None or memory_ids == []:
            if recall_metrics is not None:
                recall_metrics["vector_status"] = "not_available" if self.embeddings is None else "empty_scope"
            return {}
        try:
            result = self.embeddings.embed([query])[0]
            if recall_metrics is not None:
                fallback = getattr(result, "fallback", False) or (
                    getattr(self.embeddings, "remote", None) is not None and not getattr(result, "remote", False)
                )
                recall_metrics["vector_status"] = "fallback" if fallback else "ok" if result.vector else "empty"
            if propagate_error and (getattr(result, "fallback", False) or (
                getattr(self.embeddings, "remote", None) is not None and not getattr(result, "remote", False)
            )):
                raise RuntimeError("查询向量已降级")
            if not result.vector:
                if propagate_error:
                    raise RuntimeError("查询向量不可用")
                return {}
            query_vec = result.vector
            sql = (
                "SELECT v.memory_id, v.vector FROM memory_vectors v "
                "JOIN memories m ON m.id = v.memory_id "
                "WHERE v.model = ? AND v.dim = ? AND m.lifecycle NOT IN ('ARCHIVED', 'DELETED') "
                "AND m.privacy_level <> 'D3'"
            )
            args = [result.model, len(query_vec)]
            if memory_ids is not None:
                sql += " AND v.memory_id IN (SELECT value FROM json_each(?))"
                args.append(json_dumps(memory_ids))
            rows = self.db.query(sql, args)
            sims: dict[str, float] = {}
            for row in rows:
                try:
                    vector = unpack_vector(row["vector"])
                    if len(vector) != len(query_vec):
                        # 维度不匹配（如换嵌入模型后未回填）→ 无信号，
                        # 不参与混合排序，避免用 0 相似度稀释词面相关度。
                        continue
                    sims[row["memory_id"]] = cosine_similarity(query_vec, vector)
                except Exception:
                    continue
            return sims
        except Exception:
            if recall_metrics is not None:
                recall_metrics["vector_status"] = "error"
            if propagate_error:
                raise
            return {}

    # ---------- 写入 ----------
    def write(self, candidate: MemoryCandidate) -> Memory:
        scene_domain = candidate.scene_domain
        if scene_domain is None:
            scene_domain = scene_for(candidate.content)[0] if self.settings.memory_scene_isolation_enabled else "daily"
        if scene_domain not in DOMAINS:
            raise ValueError("未知的记忆场景")
        source_type, confidence, source_tags, notes = self.validator.validate(
            candidate.source_type, candidate.confidence, candidate.source_ref,
            verified=False,
        )
        # 内容去重：同一主体下完全相同的内容不重复入库，
        # 命中时提升使用度后复用原记忆，避免重复运行产生重复条目。
        context_tags = [tag for tag in candidate.tags if tag.startswith("context:")]
        if candidate.privacy_level == "D3":
            context_tags.append("privacy:D3")
        digest = content_hash(
            json_dumps([candidate.content, context_tags, candidate.correction_target])
            if context_tags else candidate.content
        )
        scope = "group_learning" if GROUP_LEARNING_SCOPE in candidate.tags else None
        scope_clause, scope_params = self._scope_filter(scope)
        duplicate_sql = (
            "SELECT * FROM memories WHERE subject_id = ? AND content_hash = ? "
            "AND lifecycle NOT IN ('DELETED', 'ARCHIVED') "
            "AND NOT EXISTS (SELECT 1 FROM json_each(memories.tags) WHERE value = 'context:retracted') "
            + ("AND privacy_level = 'D3' " if candidate.privacy_level == "D3" else "AND privacy_level <> 'D3' ")
            + scope_clause + " LIMIT 1"
        )
        duplicate_params = (self.subject_id, digest, *scope_params)
        existing_row = None
        if scope is None:
            existing_row = self.db.query_one(duplicate_sql, duplicate_params)
        if existing_row:
            memory = Memory.from_row(existing_row)
            self.db.execute(
                "UPDATE memories SET usage_score = MIN(1.0, usage_score + 0.05), "
                "updated_at = ? WHERE id = ?",
                (now_iso(), memory.id),
            )
            if self.audit:
                self.audit(
                    "memory_deduplicated",
                    summary=f"重复内容未重复写入，复用记忆 {memory.id}",
                    risk="low",
                    payload={"memory_id": memory.id},
                )
            return self.get(memory.id)
        mem_type = candidate.mem_type
        protection = candidate.protection_level
        if mem_type == MemoryType.PERSONALITY.value and protection == ProtectionLevel.NORMAL.value:
            protection = ProtectionLevel.PROTECTED.value
        conflict_memory_types = {
            MemoryType.USER.value,
            MemoryType.SEMANTIC.value,
            MemoryType.PERSONALITY.value,
        }
        conflicts = (
            self.find_conflicts(candidate.content, scope=scope)
            if candidate.mem_type in conflict_memory_types
            and is_conflict_assertion_candidate(candidate.content)
            and not (scope and self.settings.memory_fusion_enabled
                     and any(tag.startswith("scope:qq_member:") for tag in candidate.tags))
            else []
        )
        # 冲突检测与事实记忆分离原则：
        # 检测结果是元数据，登记入 memory_conflicts 表（状态 PENDING 待核查），
        # 不写入记忆本体的 tags，也不影响可信状态。
        tags = list(dict.fromkeys(candidate.tags + source_tags))
        retention_score = self.retention.retention_score(
            candidate.importance, candidate.context_score, candidate.stability,
            candidate.personal, candidate.emotion,
        )
        retrieval_score = self.retention.retrieval_score(
            candidate.quality, 1.0, candidate.usage_score,
            candidate.importance, candidate.context_score,
        )
        memory_id = new_id("mem")
        stamp = now_iso(timespec="microseconds")
        summary = candidate.summary or truncate(candidate.content, 120)
        # 本地写入保持原子性。向量在最外层写入提交并释放锁后生成。
        # 要么全部成功，要么整体回滚，不留半完成状态。
        with self.db.transaction(immediate=True):
            cursor = self.db.execute(
                """
                INSERT INTO memories
                (id, subject_id, mem_type, content, summary, source_type, source_ref,
                 confidence, importance, context_score, stability, personal, emotion,
                 quality, usage_score, retention_strength, stability_multiplier,
                 retention_score, retrieval_score, lifecycle, reinforcement,
                 protection_level, privacy_level, tags, content_hash, evidence, version,
                 created_at, updated_at, last_accessed_at, access_count, scene_domain)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, 1, ?, ?, NULL, 0, ?)
                ON CONFLICT DO NOTHING
                """,
                (
                    memory_id, self.subject_id, mem_type, candidate.content, summary,
                    source_type, candidate.source_ref, confidence,
                    candidate.importance, candidate.context_score, candidate.stability,
                    candidate.personal, candidate.emotion, candidate.quality,
                    candidate.usage_score, 1.0, candidate.stability_multiplier,
                    retention_score, retrieval_score, Lifecycle.ACTIVE.value, 0,
                    protection, candidate.privacy_level, json_dumps(tags),
                    digest,
                    json_dumps(candidate.evidence or []),
                    stamp, stamp, scene_domain,
                ),
            )
            if cursor.rowcount == 0:
                existing_row = self.db.query_one(duplicate_sql, duplicate_params)
                if existing_row is None:
                    raise RuntimeError("内容哈希冲突但未找到可复用的活动记忆")
                memory = Memory.from_row(existing_row)
                self.db.execute(
                    "UPDATE memories SET usage_score = MIN(1.0, usage_score + 0.05), "
                    "updated_at = ? WHERE id = ?",
                    (now_iso(), memory.id),
                )
                if self.audit:
                    self.audit(
                        "memory_deduplicated",
                        summary=f"重复内容未重复写入，复用记忆 {memory.id}",
                        risk="low",
                        payload={"memory_id": memory.id},
                    )
                return self.get(memory.id)
            for schedule in self.reviews.schedule(self.get(memory_id)):
                self.db.execute(
                    """
                    INSERT INTO memory_reviews
                    (review_id, memory_id, due_at, status, interval_days, created_at)
                    VALUES (?, ?, ?, 'PENDING', ?, ?)
                    """,
                    (new_id("rev"), memory_id, schedule["due_at"],
                     schedule["interval_days"], stamp),
                )
            if candidate.dream_id:
                self.link_dream_source(memory_id, candidate.dream_id)
            if conflicts:
                for conflict in conflicts[:3]:
                    self.link(memory_id, conflict.id, "conflicts_with", 0.6)
                    # 未验证冲突只登记为「待核查」元数据，不认定为事实矛盾
                    self.register_conflict(memory_id, conflict.id, "写入内容疑似矛盾")
            if "context:correction_pending" in candidate.tags:
                self._write_dialogue_correction(memory_id, candidate)
            written = self.get(memory_id)
            self._store_vector(memory_id, candidate.content, expected_version=written.version)
        if self.audit:
            self.audit(
                "memory_written",
                summary=f"写入记忆 {memory_id}（{mem_type} / {source_type}）",
                risk="low",
                payload={"memory_id": memory_id, "notes": notes},
            )
        return written

    def _write_dialogue_correction(self, memory_id: str, candidate: MemoryCandidate) -> None:
        from memory.dialogue_context import classify_dialogue, is_explicit_reversal

        if classify_dialogue(candidate.summary).kind != "statement":
            return
        row = self.db.query_one(
            "SELECT * FROM memories WHERE id = ? AND subject_id = ? "
            "AND lifecycle NOT IN ('ARCHIVED', 'DELETED')",
            (candidate.correction_target, self.subject_id),
        )
        previous = Memory.from_row(row) if row else None
        if (
            previous is None or previous.protected or previous.reinforcement >= 4
            or previous.is_context_only
            or previous.source_type != SourceType.USER_PROVIDED.value
            or previous.source_ref != "conversation"
            or not is_explicit_reversal(previous.assertion_text, candidate.summary)
        ):
            for possible in self.find_conflicts(candidate.summary):
                self.register_conflict(memory_id, possible.id, "纠正对象待用户确认")
            return
        reason = f"用户在同一会话纠正，替代记忆 {memory_id}"
        self.archive(previous.id, reason)
        self.db.execute(
            "UPDATE memories SET tags = ? WHERE id = ?",
            (json_dumps([*previous.tags, "context:retracted"]), previous.id),
        )
        self.db.execute(
            "UPDATE memories SET mem_type = 'user', tags = ?, confidence = ? WHERE id = ?",
            (json_dumps(["conversation", "context:correction", *(
                tag for tag in candidate.tags if tag.startswith("context:owner_turn:")
            )]), SOURCE_TRUST[SourceType.USER_PROVIDED.value], memory_id),
        )
        self.link(memory_id, previous.id, "corrects")
        self.db.execute(
            "UPDATE memory_conflicts SET status = 'RESOLVED', resolved_at = ?, "
            "resolution = ?, resolved_by = 'user' WHERE status = 'PENDING' "
            "AND (source_memory_id = ? OR target_memory_id = ?)",
            (now_iso(), reason, previous.id, previous.id),
        )

    def link_dream_source(self, memory_id: str, dream_id: str) -> None:
        self.db.execute(
            """
            INSERT INTO dream_source_links
            (link_id, content_id, source_type, real_ref, dream_ref, created_at)
            VALUES (?, ?, ?, NULL, ?, ?)
            """,
            (new_id("dsl"), memory_id, SourceType.DREAM.value, dream_id, now_iso()),
        )

    # ---------- 读取 ----------
    def get(self, memory_id: str, include_deleted: bool = False) -> Memory:
        sql = "SELECT * FROM memories WHERE id = ?"
        if not include_deleted:
            sql += " AND lifecycle != 'DELETED'"
        row = self.db.query_one(sql, (memory_id,))
        if not row:
            raise KeyError(f"记忆不存在：{memory_id}")
        return Memory.from_row(row)

    @staticmethod
    def _scope_filter(scope: str | None) -> tuple[str, list[Any]]:
        if scope is None:
            return (
                "AND NOT EXISTS (SELECT 1 FROM json_each(memories.tags) "
                "WHERE value = 'scope:group_learning')",
                [],
            )
        if scope == "group_learning":
            return (
                "AND EXISTS (SELECT 1 FROM json_each(memories.tags) "
                "WHERE value = 'scope:group_learning')",
                [],
            )
        raise ValueError("未知记忆 scope")

    def list(
        self, limit: int = 20, mem_type: str | None = None,
        include_archived: bool = False, scope: str | None = None,
        *, include_d3_dream: bool = False,
    ) -> list[Memory]:
        clauses = ["lifecycle != 'DELETED'"]
        if not include_d3_dream:
            clauses.append("privacy_level <> 'D3'")
        params: list[Any] = []
        scope_clause, scope_params = self._scope_filter(scope)
        clauses.append(scope_clause.removeprefix("AND "))
        params.extend(scope_params)
        if mem_type:
            clauses.append("mem_type = ?")
            params.append(mem_type)
        if not include_archived:
            clauses.append("lifecycle != 'ARCHIVED'")
        sql = (
            "SELECT * FROM memories WHERE " + " AND ".join(clauses)
            + " ORDER BY created_at DESC LIMIT ?"
        )
        params.append(limit)
        return [Memory.from_row(row) for row in self.db.query(sql, params)]

    @staticmethod
    def _is_question_echo(content: str) -> bool:
        """判断一条记忆是否以疑问句为主（问题回声）。

        冲突检测与事实记忆分离原则的延伸：疑问不是断言。
        用户提问被存为记忆后，会在下次提问时与查询自匹配（相关度虚高），
        挤占事实记忆的检索位置。以疑问句为主的记忆在检索排序中降权，
        但记录本身保留，不影响历史完整性。
        """
        import re

        segments = [
            seg for seg in re.split(r"[。！？；!?;\n]", content or "") if seg.strip()
        ]
        if not segments:
            return False
        markers = {"吗", "呢", "什么", "怎么", "是否", "如何", "哪", "能否"}
        interrogative = sum(1 for seg in segments if contains_any(seg, markers))
        return interrogative / len(segments) >= 0.5

    def search(
        self,
        query: str,
        limit: int | None = None,
        mem_types: list[str] | None = None,
        include_archived: bool = False,
        scope: str | None = None,
        *,
        allowed_memory_ids: list[str] | None = None,
        vector_scores: dict[str, float] | None = None,
        record_access: bool = True,
        rerank: bool = True,
        observation: dict | None = None,
        include_d3_dream: bool = False,
    ) -> list[RetrievedMemory]:
        import math

        query_tokens = keywords(query)
        # 查询侧泛化词过滤：我/想/了解 这类功能词几乎能与任何记忆词面
        # 重合，会撑起虚假相关度（如「卡皮巴拉的天敌」匹配到「我很想了解」）。
        # 只过滤查询侧；记忆侧不过滤，避免误伤合法内容。
        from core.utils import GENERIC_QUERY_TOKENS

        query_tokens = {
            token for token in query_tokens if token not in GENERIC_QUERY_TOKENS
        }
        scope_clause, scope_params = self._scope_filter(scope)
        if not include_d3_dream:
            scope_clause += " AND memories.privacy_level <> 'D3'"
        if allowed_memory_ids is not None:
            scope_clause += " AND memories.id IN (SELECT value FROM json_each(?))"
            scope_params = [*scope_params, json_dumps(allowed_memory_ids)]
        rows = self.db.query(
            "SELECT * FROM memories WHERE lifecycle != 'DELETED' " + scope_clause,
            scope_params,
        )
        if observation is not None:
            # Legacy scope filters rows, without a per-consent or dream candidate gate.
            observation["authorization"].update(
                gate="legacy_scope_only", candidate_count=len(rows), dream_excluded=0,
                dream_candidates=sum(row["source_type"] == SourceType.DREAM.value for row in rows),
            )
        vector_sims = vector_scores
        if vector_sims is None:
            vector_options = {}
            if self.settings.memory_fusion_enabled or allowed_memory_ids is not None:
                vector_options["memory_ids"] = [row["id"] for row in rows]
            if observation is not None:
                vector_options["recall_metrics"] = observation["recall"]
            vector_sims = self._vector_similarities(query, **vector_options)
        # 第一遍：分词并统计文档频率（IDF 稀有权重词主导匹配分）
        entries: list[tuple[Memory, set[str]]] = []
        doc_freq: dict[str, int] = {}
        for row in rows:
            memory = Memory.from_row(row)
            if not include_archived and memory.lifecycle == Lifecycle.ARCHIVED.value:
                continue
            if mem_types and memory.mem_type not in mem_types:
                continue
            tokens = keywords(
                memory.content + " " + memory.summary + " " + " ".join(memory.tags)
            )
            entries.append((memory, tokens))
            for token in tokens:
                doc_freq[token] = doc_freq.get(token, 0) + 1
        total_docs = max(1, len(entries))
        avg_len = sum(len(toks) for _, toks in entries) / total_docs

        def idf(token: str) -> float:
            base = math.log((total_docs + 1) / (doc_freq.get(token, 0) + 1)) + 1.0
            if len(token) == 1 and "\u4e00" <= token <= "\u9fff":
                return base * 0.25
            return base

        is_reading_query = any(w in query for w in ("红楼梦", "读物", "共读", "原文", "回末")) or bool(
            re.search(r"第[一二三四五六七八九十百千0-9]+回", query)
        )
        now_dt = datetime.now(timezone.utc)

        results: list[RetrievedMemory] = []
        for memory, memory_tokens in entries:
            overlap = query_tokens & memory_tokens if query_tokens else set()
            if query_tokens:
                # IDF 加权覆盖率：匹配到稀有词（养过/小白/猫）比匹配到
                # 常见词（记得/怎么）更有区分度；分母取记忆侧与查询侧
                # 权重和的较小值，避免长查询稀释稀有词命中的贡献。
                overlap_weight = sum(idf(t) for t in overlap)
                memory_weight = sum(idf(t) for t in memory_tokens) or 1.0
                query_weight = sum(idf(t) for t in query_tokens) or 1.0
                len_ratio = len(memory_tokens) / max(1.0, avg_len)
                len_penalty = 1.0 / (1.0 + 0.35 * max(0.0, math.log1p(max(0.0, len_ratio - 1.0))))
                relevance = (overlap_weight / min(memory_weight, query_weight)) * len_penalty
                if len(memory.content) > 2000 and not any(len(t) >= 2 for t in overlap):
                    relevance = min(relevance, 0.10)
            else:
                # 查询无有效词（或全被泛化词过滤）：给极低默认分，
                # 不应凭近因/情绪加成冒充「相关记忆」。
                relevance = 0.05
            if "reading:hongloumeng" in (memory.tags or []) and not is_reading_query:
                relevance *= 0.4
            semantic_sim = vector_sims.get(memory.id)
            if semantic_sim is not None:
                # 向量与词面混合：语义通道桥接「宠物↔猫」这类零词面重叠，
                # 词面通道保留精确匹配优势；各占一半。
                relevance = clamp(0.5 * relevance + 0.5 * semantic_sim)
            if relevance <= 0:
                continue
            adjustment = 1.0
            if self.emotion_bridge:
                adjustment = self.emotion_bridge.adjust_retrieval(1.0, memory.emotion)
            if memory.mem_type == "episodic" and relevance >= 0.12 and memory.created_at:
                try:
                    created_dt = datetime.fromisoformat(memory.created_at.replace("Z", "+00:00"))
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=timezone.utc)
                    age_hours = max(0.0, (now_dt - created_dt).total_seconds() / 3600.0)
                    if age_hours <= 24.0:
                        recency_boost = 1.25 if age_hours <= 1.0 else 1.0 + 0.25 * (24.0 - age_hours) / 23.0
                        adjustment *= recency_boost
                except (ValueError, TypeError):
                    pass
            score, components = self.scorer.score(memory, relevance, adjustment)
            reasons = [f"来源={memory.source_type}", f"置信度={memory.confidence:.2f}"]
            if semantic_sim is not None and semantic_sim >= 0.45:
                reasons.append(f"语义相似度={semantic_sim:.2f}")
            if self._is_question_echo(memory.content):
                # 问题回声不是证据：疑问句为主的记忆降权，不挤占事实记忆
                score *= 0.55
                reasons.append("问题回声，检索降权")
            if memory.source_type == SourceType.DREAM.value:
                reasons.append("梦境来源，不可当作现实经历")
            results.append(
                RetrievedMemory(
                    memory=memory, score=score, relevance=relevance,
                    components=components, reasons=reasons,
                )
            )
        # 保留强度不能让无关旧记录挤掉当前问题的证据。
        results.sort(key=lambda item: item.score * item.relevance, reverse=True)
        if limit is None:
            if self.emotion_bridge:
                # 使用情绪系统定义的标准检索广度（AttentionState.retrieval_breadth），
                # 与状态输出中的 attention_breadth 保持一致，避免两处口径不同。
                from emotion.emotion_manager import AttentionState

                limit = AttentionState(
                    self.emotion_bridge.emotion.current()
                ).retrieval_breadth()
            else:
                limit = 5
        # 兜底：非法 limit（负数/零/非整数）一律回落到默认值，避免切片丢尾
        if not isinstance(limit, int) or limit <= 0:
            limit = 5
        if rerank and not include_d3_dream and self.reranker is not None:
            # 重排序只作用于有界候选集，不修改原文、来源或证据相关度。
            pool = results[:max(limit, min(3 * limit, 50))]
            results = self._rerank(query, pool) + results[len(pool):]
        top = results[:limit]
        if record_access:
            self._mark_accessed([item.memory.id for item in top])
        return top

    def _rerank(self, query: str, items: list[RetrievedMemory]) -> list[RetrievedMemory]:
        import math

        if not items or self.reranker is None:
            return items
        candidates = tuple(
            RetrievalCandidate(item.memory.id, item.memory.content, item.memory.summary,
                               item.score, item.relevance)
            for item in items
        )
        try:
            scores = self.reranker.rerank(query, candidates)
            by_id = {item.memory.id: item for item in items}
            if not isinstance(scores, tuple) or len(scores) != len(items):
                raise ValueError("invalid_rerank_count")
            if not all(isinstance(score, RerankScore) and math.isfinite(score.score) for score in scores):
                raise ValueError("invalid_rerank_scores")
            if {score.memory_id for score in scores} != set(by_id):
                raise ValueError("invalid_rerank_ids")
            ordered = sorted(scores, key=lambda score: score.score, reverse=True)
            return [by_id[score.memory_id] for score in ordered]
        except Exception:
            for item in items:
                item.reasons.append("重排序不可用，保留原检索顺序")
            return items

    def _mark_accessed(self, memory_ids: list[str]) -> None:
        if not memory_ids:
            return
        stamp = now_iso()
        for memory_id in memory_ids:
            self.db.execute(
                "UPDATE memories SET access_count = access_count + 1, "
                "usage_score = MIN(1.0, usage_score + 0.02), "
                "last_accessed_at = ?, updated_at = ? WHERE id = ?",
                (stamp, stamp, memory_id),
            )

    # ---------- 关联与冲突 ----------
    def link(self, from_id: str, to_id: str, relation_type: str, weight: float = 0.5) -> None:
        self.db.execute(
            """
            INSERT INTO memory_relations
            (relation_id, from_id, to_id, relation_type, weight, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (new_id("rel"), from_id, to_id, relation_type, clamp(weight), now_iso()),
        )

    def related(self, memory_id: str) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM memory_relations WHERE from_id = ? OR to_id = ?",
            (memory_id, memory_id),
        )
        return [dict(row) for row in rows]

    def find_conflicts(
        self, content: str, limit: int = 3, scope: str | None = None
    ) -> list[Memory]:
        if not is_conflict_assertion_candidate(content):
            return []
        tokens = keywords(content)
        if not tokens:
            return []
        scope_clause, scope_params = self._scope_filter(scope)
        rows = self.db.query(
            "SELECT * FROM memories WHERE lifecycle NOT IN ('DELETED', 'ARCHIVED') "
            "AND privacy_level <> 'D3' " + scope_clause + " LIMIT 500",
            scope_params,
        )
        conflicts: list[Memory] = []
        for row in rows:
            memory = Memory.from_row(row)
            if memory.mem_type not in {
                MemoryType.USER.value,
                MemoryType.SEMANTIC.value,
                MemoryType.PERSONALITY.value,
            } or memory.is_context_only or not is_conflict_assertion_candidate(memory.assertion_text):
                continue
            other = keywords(memory.assertion_text)
            shared = tokens & other
            if len(shared) < 2:
                continue
            ratio = len(shared) / max(1, min(len(tokens), len(other)))
            if ratio < 0.5:
                continue
            # 矛盾判定统一走 core.utils.contradict_by_negation：
            # 否定绑定到多字关键词 + 疑问引用不算断言。
            if contradict_by_negation(content, memory.assertion_text):
                conflicts.append(memory)
            if len(conflicts) >= limit:
                break
        return conflicts

    # ---------- 冲突元数据（冲突检测与事实记忆分离原则） ----------
    def register_conflict(
        self, source_id: str, target_id: str, reason: str
    ) -> str | None:
        """登记一条未验证冲突（状态 PENDING 待核查）。

        规则 2：未验证冲突只标记为待核查，不认定为事实矛盾。
        规则 3：同一对记忆的记录去重，不反复传播——跨会话重复检测到同一对时，
        无论既有记录处于 PENDING、RESOLVED 还是 CONFIRMED，都直接复用旧记录，
        不再新登记，避免已判定过的内容被当成新证据反复入队。
        """
        row = self.db.query_one(
            "SELECT id FROM memory_conflicts WHERE subject_id = ? "
            "AND ((source_memory_id = ? AND target_memory_id = ?) "
            "OR (source_memory_id = ? AND target_memory_id = ?)) "
            "ORDER BY created_at ASC LIMIT 1",
            (self.subject_id, source_id, target_id, target_id, source_id),
        )
        if row:
            return row["id"]
        conflict_id = new_id("cfl")
        self.db.execute(
            "INSERT INTO memory_conflicts "
            "(id, subject_id, source_memory_id, target_memory_id, reason, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'PENDING', ?)",
            (conflict_id, self.subject_id, source_id, target_id, reason, now_iso()),
        )
        if self.audit:
            self.audit(
                "conflict_pending_registered",
                summary=f"登记待核查冲突 {conflict_id}",
                risk="low",
                payload={"source": source_id, "target": target_id, "reason": reason},
            )
        return conflict_id

    def resolve_conflict(
        self, conflict_id: str, resolution: str, resolved_by: str, *, verified: bool
    ) -> dict[str, Any]:
        """解除或确认一条冲突，并同步更新相关记忆状态（原则第 4 条）。

        verified=True：确认为事实矛盾 → 相关记忆置信度下调（*0.8）。
        verified=False：判定为误报/已解除 → 记录解除，不改动记忆本体。
        """
        affected: list[str] = []
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT * FROM memory_conflicts WHERE id = ? AND subject_id = ?",
                (conflict_id, self.subject_id),
            )
            if not row:
                raise KeyError(f"冲突记录不存在：{conflict_id}")
            if row["status"] != "PENDING":
                return {
                    "conflict_id": conflict_id,
                    "status": row["status"],
                    "affected_memories": [],
                }
            cur = self.db.execute(
                "UPDATE memory_conflicts SET status = ?, resolved_at = ?, "
                "resolution = ?, resolved_by = ? WHERE id = ? AND status = 'PENDING'",
                (
                    "CONFIRMED" if verified else "RESOLVED",
                    now_iso(),
                    resolution,
                    resolved_by,
                    conflict_id,
                ),
            )
            if cur.rowcount == 1 and verified:
                # 确认为事实矛盾 → 同步下调相关记忆置信度（记忆状态更新）
                for mid in (row["source_memory_id"], row["target_memory_id"]):
                    self._bump_version(mid, f"冲突 {conflict_id} 确认，下调置信度")
                    self.db.execute(
                        "UPDATE memories SET confidence = MAX(0.1, confidence * 0.8), "
                        "updated_at = ? WHERE id = ?",
                        (now_iso(), mid),
                    )
                    affected.append(mid)
        if self.audit:
            self.audit(
                "conflict_resolved",
                actor=resolved_by,
                summary=f"冲突 {conflict_id} {'确认' if verified else '解除'}",
                risk="medium" if verified else "low",
                result=resolution,
                payload={"verified": verified, "affected": affected},
            )
        return {
            "conflict_id": conflict_id,
            "status": "CONFIRMED" if verified else "RESOLVED",
            "affected_memories": affected,
            "resolution": resolution,
        }

    def conflict_views(self, memory_ids: list[str], *, require_both: bool = False) -> dict[str, list[str]]:
        """汇总与给定记忆相关的冲突记录。

        返回 verified（已确认矛盾，参与可信状态判定）与 pending（待核查，
        仅作提示，不影响可信状态）两类描述。
        """
        if not memory_ids:
            return {"verified": [], "pending": []}
        placeholders = ",".join("?" for _ in memory_ids)
        join = "AND" if require_both else "OR"
        rows = self.db.query(
            "SELECT * FROM memory_conflicts WHERE subject_id = ? AND status IN "
            "('CONFIRMED', 'PENDING') AND (source_memory_id IN "
            f"({placeholders}) {join} target_memory_id IN ({placeholders}))",
            (self.subject_id, *memory_ids, *memory_ids),
        )
        views: dict[str, list[str]] = {"verified": [], "pending": []}
        for row in rows:
            desc = (
                f"冲突 {row['id']}（{row['status']}）："
                f"{row['source_memory_id']} ↔ {row['target_memory_id']}"
                + (f"｜{row['reason']}" if row["reason"] else "")
            )
            views["verified" if row["status"] == "CONFIRMED" else "pending"].append(desc)
        return views

    # ---------- 强化与保护 ----------
    def reinforce(
        self, memory_id: str, evidence_ref: str, *, independent: bool = True
    ) -> tuple[bool, str]:
        memory = self.get(memory_id)
        if not independent:
            return False, "同源重复不构成独立证据"
        if evidence_ref and evidence_ref in memory.tags:
            return False, "相同证据引用不能重复强化"
        next_level = ReinforcementPolicy.next_level(
            memory.reinforcement,
            independent_evidence=independent,
            explicit_protection=memory.protected,
        )
        if next_level == memory.reinforcement:
            return False, "未达到强化条件"
        tags = memory.tags + ([evidence_ref] if evidence_ref else [])
        self.db.execute(
            "UPDATE memories SET reinforcement = ?, "
            "stability_multiplier = MIN(4.0, stability_multiplier + 0.2), "
            "usage_score = MIN(1.0, usage_score + 0.1), tags = ?, updated_at = ? "
            "WHERE id = ?",
            (next_level, json_dumps(tags), now_iso(), memory_id),
        )
        if self.audit:
            self.audit(
                "memory_reinforced",
                summary=f"记忆 {memory_id} 强化到 L{next_level}",
                risk="low",
                evidence_refs=[evidence_ref] if evidence_ref else [],
            )
        return True, f"已强化到 L{next_level}"

    def _bump_version(
        self, memory_id: str, reason: str, *, store_content: bool = True
    ) -> None:
        """语义变更前留存修订记录并递增版本（M03 版本管理）。

        快照内容、摘要、置信度、生命周期与保护等级的旧值；
        store_content=False 用于完整删除路径——遵守 MSM 删除语义，
        修订只记事实不保留原文。调用方已包事务时无需自开事务。
        """
        row = self.db.query_one("SELECT * FROM memories WHERE id = ?", (memory_id,))
        if row is None:
            return
        self.db.execute(
            """
            INSERT INTO memory_revisions
            (revision_id, memory_id, version, old_content, old_summary,
             old_confidence, old_lifecycle, old_protection_level, reason, changed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("mrev"), memory_id, int(row["version"] or 1),
                (row["content"] or "") if store_content else "",
                (row["summary"] or "") if store_content else "",
                float(row["confidence"]), row["lifecycle"], row["protection_level"],
                reason, now_iso(),
            ),
        )
        self.db.execute(
            "UPDATE memories SET version = version + 1 WHERE id = ?",
            (memory_id,),
        )

    def revisions(self, memory_id: str) -> list[dict[str, Any]]:
        """查询某条记忆的修订历史（旧值 + 依据 + 时间，按版本升序）。"""
        rows = self.db.query(
            "SELECT * FROM memory_revisions WHERE memory_id = ? ORDER BY version",
            (memory_id,),
        )
        return [dict(row) for row in rows]

    def grant_protection(
        self, memory_id: str, level: str, *, authorized_by: str
    ) -> bool:
        if authorized_by != self.subject_id:
            raise PermissionError("保护等级提升需要主体明确授权")
        if level not in {ProtectionLevel.PROTECTED.value, ProtectionLevel.CORE.value}:
            raise ValueError("未知保护等级")
        self._bump_version(memory_id, f"保护等级提升为 {level}")
        self.db.execute(
            "UPDATE memories SET protection_level = ?, updated_at = ? WHERE id = ?",
            (level, now_iso(), memory_id),
        )
        if self.audit:
            self.audit(
                "memory_protection_granted",
                summary=f"记忆 {memory_id} 提升为 {level}",
                risk="medium",
                actor=authorized_by,
            )
        return True

    # ---------- 衰减与生命周期 ----------
    def decay_tick(self) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT * FROM memories WHERE lifecycle NOT IN ('DELETED')"
        )
        transitions: dict[str, int] = {}
        auto_deleted = 0
        for row in rows:
            memory = Memory.from_row(row)
            if memory.is_group_learning or "context:retracted" in memory.tags:
                continue
            strength, retrieval = self.retention.compute(memory)
            next_stage, reason = self.lifecycle.evaluate(memory)
            cursor = self.db.execute(
                "UPDATE memories SET retention_strength = ?, retrieval_score = ?, "
                "lifecycle = ?, updated_at = ? "
                "WHERE id = ? AND lifecycle = ? AND version = ?",
                (strength, retrieval, next_stage, now_iso(), memory.id,
                 memory.lifecycle, memory.version),
            )
            if cursor.rowcount == 0:
                continue
            if next_stage != memory.lifecycle:
                transitions[next_stage] = transitions.get(next_stage, 0) + 1
                record_lifecycle_event(
                    self.db, memory.id, memory.lifecycle, next_stage, reason
                )
            if (
                self.retention.can_auto_delete(memory)
                and strength < 0.03
                and next_stage == Lifecycle.ARCHIVED.value
            ):
                self.delete(
                    memory.id,
                    reason="短时记忆自然衰减清理",
                    authorized_by="memory_decay",
                    force=False,
                )
                auto_deleted += 1
        return {"transitions": transitions, "auto_deleted": auto_deleted}

    def archive(self, memory_id: str, reason: str = "手动归档") -> bool:
        with self.db.transaction(immediate=True):
            memory = self.get(memory_id)
            if memory.lifecycle == Lifecycle.ARCHIVED.value:
                return False
            self._bump_version(memory_id, reason)
            self.db.execute(
                "UPDATE memories SET lifecycle = 'ARCHIVED', updated_at = ? WHERE id = ?",
                (now_iso(), memory_id),
            )
            self.db.execute(
                "UPDATE memory_conflicts SET status = 'RESOLVED', resolved_at = ?, "
                "resolution = ?, resolved_by = 'memory_lifecycle' "
                "WHERE status IN ('PENDING', 'CONFIRMED') AND "
                "(source_memory_id = ? OR target_memory_id = ?)",
                (now_iso(), f"相关记忆已归档：{reason}", memory_id, memory_id),
            )
            record_lifecycle_event(self.db, memory_id, memory.lifecycle, "ARCHIVED", reason)
        return True

    def restore_archive(self, memory_id: str, reason: str = "手动恢复") -> bool:
        with self.db.transaction(immediate=True):
            memory = self.get(memory_id, include_deleted=True)
            if (memory.lifecycle != Lifecycle.ARCHIVED.value or memory.is_group_learning
                    or "context:retracted" in memory.tags):
                return False
            self._bump_version(memory_id, reason)
            self.db.execute(
                "UPDATE memories SET lifecycle = 'ACTIVE', updated_at = ? WHERE id = ?",
                (now_iso(), memory_id),
            )
            # Kept vectors become eligible through the lifecycle join.
            record_lifecycle_event(self.db, memory_id, memory.lifecycle, "ACTIVE", reason)
            return True

    def write_derived_summary(self, memory_id: str, expected_version: int, summary: str) -> None:
        with self.db.transaction(immediate=True):
            cursor = self.db.execute(
                "UPDATE memories SET summary = ?, updated_at = ? "
                "WHERE id = ? AND lifecycle = 'ACTIVE' AND version = ?",
                (summary, now_iso(), memory_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise StaleMemoryWriteError("stale_version_or_lifecycle")

    def delete(
        self, memory_id: str, *, reason: str, authorized_by: str, force: bool = False
    ) -> dict[str, Any]:
        """删除记忆并传播到关联数据。

        受保护/人格记忆只能由主体明确授权删除；普通模块调用会被拒绝。
        """
        with self.db.transaction(immediate=True):
            memory = self.get(memory_id)
            if memory.protected or memory.reinforcement >= 4:
                if authorized_by != self.subject_id or not force:
                    return {
                        "deleted": False,
                        "reason": "受保护记忆或 L4 核心记忆需要主体明确授权",
                    }
            from_at = memory.lifecycle
            self.db.execute(
                "INSERT OR IGNORE INTO memory_tombstones (memory_id, deleted_at, actor) VALUES (?, ?, ?)",
                (memory_id, now_iso(), authorized_by),
            )
            # 数据库、关系、复查、摘要等副本同步处理；备份需要独立清理流程。
            self.db.execute(
                "DELETE FROM memory_relations WHERE from_id = ? OR to_id = ?",
                (memory_id, memory_id),
            )
            self.db.execute("DELETE FROM memory_reviews WHERE memory_id = ?", (memory_id,))
            # 删除前留存修订（不保留原文，遵守完整删除语义）并递增版本
            self._bump_version(memory_id, f"完整删除：{reason}", store_content=False)
            self.db.execute(
                "UPDATE memory_revisions SET old_content = '', old_summary = '' "
                "WHERE memory_id = ?",
                (memory_id,),
            )
            self.db.execute(
                "UPDATE memories SET content = '', summary = '', lifecycle = 'DELETED', "
                "tags = ?, updated_at = ? WHERE id = ?",
                (json_dumps(["deleted"]), now_iso(), memory_id),
            )
            self.db.execute(
                "DELETE FROM dream_source_links WHERE content_id = ?", (memory_id,)
            )
            # 向量副本同步清理，避免孤儿行
            self.db.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (memory_id,))
            # 冲突元数据同步：删除记忆后关闭其未决与已确认冲突（原则第 4 条）
            self.db.execute(
                "UPDATE memory_conflicts SET status = 'RESOLVED', resolved_at = ?, "
                "resolution = '相关记忆已删除', resolved_by = ? "
                "WHERE status IN ('PENDING', 'CONFIRMED') AND "
                "(source_memory_id = ? OR target_memory_id = ?)",
                (now_iso(), authorized_by, memory_id, memory_id),
            )
            record_lifecycle_event(self.db, memory_id, from_at, "DELETED", reason)
        if self.audit:
            self.audit(
                "memory_deleted",
                actor=authorized_by,
                summary=f"删除记忆 {memory_id}",
                risk="high",
                result=reason,
                payload={"backup_purge_required": True},
            )
        return {
            "deleted": True,
            "memory_id": memory_id,
            "reason": reason,
            "backup_purge_required": True,
            "note": "数据库、索引与关联已清理；备份副本需走独立清理流程。",
        }

    # ---------- 复查 ----------
    def due_reviews(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM memory_reviews WHERE status = 'PENDING' AND due_at <= ? "
            "ORDER BY due_at ASC LIMIT ?",
            (now_iso(), limit),
        )
        return [dict(row) for row in rows]

    def complete_review(self, review_id: str, result: str = "reviewed") -> None:
        self.db.execute(
            "UPDATE memory_reviews SET status = 'DONE', completed_at = ?, result = ? "
            "WHERE review_id = ?",
            (now_iso(), result, review_id),
        )

    # ---------- 睡眠整合 ----------
    def consolidate(self, session_id: str | None = None) -> dict[str, Any]:
        promoted = 0
        archived = 0
        for memory in self.list(limit=200, mem_type=MemoryType.WORKING.value):
            if memory.importance >= 0.6 and memory.access_count >= 1:
                self.db.execute(
                    "UPDATE memories SET mem_type = 'episodic', "
                    "stability_multiplier = MIN(4.0, stability_multiplier + 0.1), "
                    "updated_at = ? WHERE id = ?",
                    (now_iso(), memory.id),
                )
                promoted += 1
            elif memory.importance < 0.4 and memory.age_days > 0.5:
                self.archive(memory.id, "睡眠整合：低价值短时记忆归档")
                archived += 1
        if self.audit:
            self.audit(
                "memory_consolidated",
                summary=f"睡眠整合完成：提升 {promoted} 条，归档 {archived} 条",
                risk="low",
                payload={"session_id": session_id},
            )
        return {"promoted": promoted, "archived": archived}

    # ---------- 完整性 ----------
    def integrity_hash(self) -> str:
        from core.utils import hash_payload

        rows = self.db.query(
            "SELECT id, content, source_type, lifecycle FROM memories "
            "WHERE lifecycle != 'DELETED' ORDER BY id"
        )
        return hash_payload([dict(row) for row in rows])

    def stats(self) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT mem_type, lifecycle, COUNT(*) AS count FROM memories "
            "GROUP BY mem_type, lifecycle"
        )
        return {
            "total": sum(row["count"] for row in rows),
            "breakdown": [
                {"type": row["mem_type"], "lifecycle": row["lifecycle"],
                 "count": row["count"]}
                for row in rows
            ],
        }
