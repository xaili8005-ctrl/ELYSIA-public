"""学习成果三级验证闭环（阶段 2，方案第六条）。

三级验证：
1. 一致性验证（CONSISTENCY）—— 新知识与既有记忆无矛盾
2. 可复述验证（RETELL）—— 主体能用自己的话解释核心要点
3. 应用验证（APPLICATION）—— 知识能被实际用来回答相关问题

每一级独立判定、独立记录，可部分通过（全过 → confidence 升；仅过部分 → 维持 HYPOTHESIS）。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class VerificationResult:
    level: str        # CONSISTENCY / RETELL / APPLICATION
    passed: bool
    details: str      # 简短可读的验证理由
    conflicts: list[str] | None = None  # 一致性验证发现的 memory_conflicts id 列表


class Verifier:
    """三级验证执行器。依赖 memory_manager、model_manager、db。"""

    def __init__(
        self,
        db: Any,
        memory: Any,           # MemoryManager（提供 search / check_conflict / register_conflict）
        model: Any | None = None,  # ModelManager（复述和应用验证；不可用时判定失败）
        write_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        self.db = db
        self.memory = memory
        self.model = model
        self._write_guard = write_guard

    @contextmanager
    def _write_section(self) -> Iterator[bool]:
        if self._write_guard is None:
            yield True
            return
        with self._write_guard() as allowed:
            yield allowed

    # ---------- 第一级：一致性 ----------

    def verify_consistency(
        self, knowledge_text: str, session_id: str
    ) -> VerificationResult:
        """新知识与既有记忆的冲突检查。

        实现策略（零依赖、与冲突五规则对齐）：
        - 用关键词从新知识中抽 3-5 个核心名词短语；
        - 检索既有记忆，看是否有明显矛盾信号（否定词 + 重叠关键词）；
        - 发现疑似矛盾 → 走冲突登记（memory_conflicts PENDING），不直接判错。
        """
        keywords = self._extract_keywords(knowledge_text, top_n=5)
        conflicts: list[str] = []

        for kw in keywords:
            related = self.memory.search(kw, limit=3)
            for item in related:
                stored_text = item.memory.content
                # 简单启发式：同一关键词两侧同时出现否定词 → 疑似矛盾
                if self._text_conflicts_with(knowledge_text, stored_text, kw):
                    # 登记 PENDING 冲突（不认定事实矛盾）
                    conflict_id = self._register_pending_conflict(
                        session_id, kw, item.memory.id, knowledge_text, stored_text
                    )
                    if conflict_id:
                        conflicts.append(conflict_id)

        if conflicts:
            return VerificationResult(
                level="CONSISTENCY",
                passed=True,  # 发现的是 PENDING 冲突，不阻断入库
                details=(
                    f"与既有记忆发现 {len(conflicts)} 条疑似矛盾，"
                    "已登记 PENDING 待核查，不阻断知识入库。"
                ),
                conflicts=conflicts,
            )

        return VerificationResult(
            level="CONSISTENCY",
            passed=True,
            details="与既有记忆无明显矛盾。",
            conflicts=None,
        )

    @staticmethod
    def _text_conflicts_with(new_text: str, stored_text: str, keyword: str) -> bool:
        """检测两段文本是否围绕同一关键词表达矛盾观点（启发式）。"""
        negators = ("不是", "并非", "不等于", "不可以", "不能", "不属于", "不同于", "禁止", "不允许",
                    "no", "not", "don't", "cannot", "never")
        has_neg_a = any(n in new_text.lower() for n in negators)
        has_neg_b = any(n in stored_text.lower() for n in negators)
        if has_neg_a != has_neg_b:
            # 一边否定一边肯定 + 关键词重叠 → 疑似
            return True
        return False

    @staticmethod
    def _extract_keywords(text: str, top_n: int = 5) -> list[str]:
        """极简关键词抽取：中文按常见名词长度短语 + 英文单词大写者，去重去停用词。"""
        stopwords = {
            "的", "了", "是", "在", "和", "与", "及", "有", "也", "就", "都", "又",
            "这", "那", "一个", "一种", "可以", "能够", "需要", "我们", "他们",
            "the", "a", "an", "is", "are", "was", "were", "of", "to", "in",
            "and", "or", "it", "its", "this", "that", "can", "may", "might",
        }
        # 中文双/三字短语
        zh_phrases = re.findall(r"[\u4e00-\u9fff]{2,3}", text)
        # 英文大写/大写开头单词
        en_words = re.findall(r"[A-Z][a-zA-Z]{1,}|[a-z]{4,}", text)
        pool = [p for p in zh_phrases + en_words if p.lower() not in stopwords]
        # 简单频次排序
        freq: dict[str, int] = {}
        for p in pool:
            freq[p] = freq.get(p, 0) + 1
        ranked = sorted(freq.items(), key=lambda x: -x[1])
        return [w for w, _ in ranked[:top_n]] if ranked else pool[:top_n]

    def _register_pending_conflict(
        self,
        session_id: str,
        keyword: str,
        target_memory_id: str,
        new_text: str,
        stored_text: str,
    ) -> str | None:
        """在 memory_conflicts 表登记一条 PENDING 待核查冲突（不直接判定事实矛盾）。"""
        from core.utils import new_id, now_iso
        stamp = now_iso()
        conflict_id = new_id("cnf")
        try:
            with self._write_section() as allowed:
                if not allowed:
                    return None
                with self.db.transaction():
                    session_row = self.db.query_one(
                        "SELECT status, memory_id FROM learning_sessions WHERE session_id = ?",
                        (session_id,),
                    )
                    if not session_row or session_row["status"] != "ACTIVE":
                        return None
                    source_mid = session_row["memory_id"] if session_row and session_row["memory_id"] else session_id
                    self.db.execute(
                        """
                        INSERT INTO memory_conflicts
                        (id, subject_id, source_memory_id, target_memory_id, reason, status, created_at)
                        VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
                        """,
                        (conflict_id, "elysia", source_mid, target_memory_id,
                         f"学习 session({session_id}) 关键词'{keyword}'疑似矛盾：新='{new_text[:80]}' 旧='{stored_text[:80]}'",
                         stamp),
                    )
            return conflict_id
        except Exception:
            return None

    # ---------- 第二级：可复述 ----------

    def verify_retell(
        self, knowledge_text: str, session_id: str
    ) -> VerificationResult:
        """让模型用自己的话复述，检查核心要点覆盖度。

        降级策略：没有 model 时 → 用关键词重叠度代替（纯本地）。
        """
        if self.model is None:
            return VerificationResult(
                level="RETELL", passed=False, details="没有可用模型，不能确认可复述。",
            )

        try:
            messages = [
                {"role": "system",
                 "content": "你是一个严谨的知识复述者，用自己的话把用户给的知识要点概括出来，"
                            "不要逐字抄，也不要增加原文没有的内容。只输出复述内容，不加前缀。"},
                {"role": "user", "content": knowledge_text},
            ]
            response = self.model.generate(messages, context={"purpose": "learning"})
            if getattr(response, "fallback", False) or getattr(response, "error", None):
                return VerificationResult(
                    level="RETELL", passed=False,
                    details="复述请求未由真实模型完成，判定失败。",
                )
            retell_text = response.text.strip()
            if not retell_text or len(retell_text) < 10:
                return VerificationResult(
                    level="RETELL", passed=False,
                    details="复述输出为空或过短，主体还没学会。",
                )
            # 覆盖度 = 原文关键词被复述覆盖的比例
            original_kw = set(self._extract_keywords(knowledge_text, top_n=8))
            retell_kw = set(self._extract_keywords(retell_text, top_n=8))
            if not original_kw:
                return VerificationResult(
                    level="RETELL", passed=False,
                    details="无法提取可检验的核心要点，判定失败。",
                )
            coverage = len(original_kw & retell_kw) / len(original_kw)
            if coverage >= 0.5:
                return VerificationResult(
                    level="RETELL", passed=True,
                    details=f"复述覆盖核心要点（覆盖率 {coverage:.0%}）。",
                )
            return VerificationResult(
                level="RETELL", passed=False,
                details=f"复述未覆盖核心要点（覆盖率 {coverage:.0%} < 阈值 50%）。",
            )
        except Exception as exc:
            return VerificationResult(
                level="RETELL", passed=False,
                details=f"复述执行异常：{exc}",
            )

    # ---------- 第三级：应用 ----------

    def verify_application(
        self, knowledge_text: str, session_id: str
    ) -> VerificationResult:
        """让模型回答一个需要用到该知识的小问题，检查是否答对。

        降级策略：无 model 时 → 用关键词重叠度代替（纯本地）。
        """
        if self.model is None:
            return VerificationResult(
                level="APPLICATION", passed=False, details="没有可用模型，不能确认应用能力。",
            )

        try:
            # 先生成一个小测试问题：围绕 topic 的一个'为什么/是什么'
            q_gen = [
                {"role": "system",
                 "content": "你是知识检验员。根据给定的知识，生成一个能检验是否真正理解的问题。"
                            "只输出问题本身，1-2 句即可。不要加前缀。"},
                {"role": "user", "content": knowledge_text[:400]},
            ]
            q_resp = self.model.generate(q_gen, context={"purpose": "learning"})
            if getattr(q_resp, "fallback", False) or getattr(q_resp, "error", None):
                return VerificationResult(
                    level="APPLICATION", passed=False,
                    details="测试问题未由真实模型生成，判定失败。",
                )
            question = q_resp.text.strip()
            if not question or len(question) < 5:
                return VerificationResult(
                    level="APPLICATION", passed=False,
                    details="测试问题为空或过短，判定失败。",
                )

            # 回答检验
            a_gen = [
                {"role": "system",
                 "content": "你是一个正在学习该知识的人，请基于你对知识的理解回答上面的问题。"
                            "只输出答案，不要加前缀。"},
                {"role": "user", "content": f"知识：{knowledge_text[:400]}\n问题：{question}"},
            ]
            a_resp = self.model.generate(a_gen, context={"purpose": "learning"})
            if getattr(a_resp, "fallback", False) or getattr(a_resp, "error", None):
                return VerificationResult(
                    level="APPLICATION", passed=False,
                    details="应用回答未由真实模型完成，判定失败。",
                )
            answer = a_resp.text.strip()
            if not answer or len(answer) < 5:
                return VerificationResult(
                    level="APPLICATION", passed=False,
                    details="应用回答为空。",
                )

            # 评分：答案关键词与原知识关键词的重叠度
            kws_knowledge = set(self._extract_keywords(knowledge_text, top_n=8))
            kws_answer = set(self._extract_keywords(answer, top_n=8))
            if not kws_knowledge:
                return VerificationResult(
                    level="APPLICATION", passed=False,
                    details="无关键词可对比，判定失败。",
                )
            overlap = len(kws_knowledge & kws_answer) / len(kws_knowledge)
            if overlap >= 0.4:
                return VerificationResult(
                    level="APPLICATION", passed=True,
                    details=f"应用回答覆盖了知识要点（重叠 {overlap:.0%}）。",
                )
            return VerificationResult(
                level="APPLICATION", passed=False,
                details=f"应用回答未覆盖知识要点（重叠 {overlap:.0%} < 阈值 40%）。",
            )
        except Exception as exc:
            return VerificationResult(
                level="APPLICATION", passed=False,
                details=f"应用验证异常：{exc}",
            )

    # ---------- 跑完一级并写回 session ----------

    def run_level(self, session_id: str, level: str) -> VerificationResult:
        """执行指定级别验证，并在重要写入闸门内更新 session 记录。"""
        with self._write_section() as allowed:
            if not allowed:
                return VerificationResult(level, False, "重要写入已暂停，学习验证未开始")
            row = self.db.query_one(
                "SELECT * FROM learning_sessions WHERE session_id = ?", (session_id,)
            )
            if not row:
                return VerificationResult(level, False, f"session 不存在: {session_id}")
            if row["status"] != "ACTIVE":
                return VerificationResult(level, False, "学习会话已暂停或结束，验证未开始")
            knowledge = row["knowledge"] or ""

        if level == "CONSISTENCY":
            result = self.verify_consistency(knowledge, session_id)
        elif level == "RETELL":
            result = self.verify_retell(knowledge, session_id)
        elif level == "APPLICATION":
            result = self.verify_application(knowledge, session_id)
        else:
            return VerificationResult(level, False, f"未知验证级别: {level}")

        with self._write_section() as allowed:
            if not allowed:
                return VerificationResult(
                    level, False, "重要写入已暂停，验证结果未写入", result.conflicts
                )
            with self.db.transaction():
                current = self.db.query_one(
                    "SELECT status, knowledge FROM learning_sessions WHERE session_id = ?",
                    (session_id,),
                )
                if not current:
                    return VerificationResult(level, False, "学习会话已删除，验证结果未写入")
                if current["status"] != "ACTIVE":
                    return VerificationResult(
                        level, False, "学习会话已暂停或结束，验证结果未写入", result.conflicts
                    )
                if (current["knowledge"] or "") != knowledge:
                    return VerificationResult(
                        level, False, "学习知识已变化，验证结果未写入", result.conflicts
                    )
                column = {
                    "CONSISTENCY": "consistency_pass",
                    "RETELL": "retell_pass",
                    "APPLICATION": "application_pass",
                }[level]
                self.db.execute(
                    f"UPDATE learning_sessions SET {column} = ?, updated_at = ? "
                    "WHERE session_id = ?",
                    (1 if result.passed else 0, self._now(), session_id),
                )
                self._recompute_verification_count(session_id)
        return result

    def run_all(self, session_id: str) -> list[VerificationResult]:
        """按顺序跑完三级验证，返回全部结果列表。"""
        levels = ["CONSISTENCY", "RETELL", "APPLICATION"]
        results: list[VerificationResult] = []
        for lv in levels:
            results.append(self.run_level(session_id, lv))
        return results

    def _recompute_verification_count(self, session_id: str) -> None:
        row = self.db.query_one(
            "SELECT consistency_pass, retell_pass, application_pass "
            "FROM learning_sessions WHERE session_id = ?",
            (session_id,),
        )
        if not row:
            return
        count = 0
        if row["consistency_pass"] == 1:
            count += 1
        if row["retell_pass"] == 1:
            count += 1
        if row["application_pass"] == 1:
            count += 1
        # 全通过 → 推进 stage 到 DONE
        stage = "DONE" if count == 3 else "APPLICATION"
        status = "DONE" if count == 3 else "ACTIVE"
        self.db.execute(
            "UPDATE learning_sessions SET verification_count = ?, stage = ?, status = ?, "
            "updated_at = ? WHERE session_id = ? AND status = 'ACTIVE'",
            (count, stage, status, self._now(), session_id),
        )

    @staticmethod
    def _now() -> str:
        from core.utils import now_iso
        return now_iso()
