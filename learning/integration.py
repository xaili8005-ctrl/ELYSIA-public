"""阶段 3：学习 → 人格联动 + 知识关联网络。

触发时机：session 三级验证全过（verification_count=3，status=DONE）。
- 兴趣-人格联动：topic 关键词匹配 L3 preferences → propose_change("L3", key, delta)
  L3 alpha=0.15, AUTO_CHANGE_LIMIT=0.20 → 小幅学习成功自动应用；
  同一偏好累计大幅变化（>0.20）自动挂 PENDING_REVIEW，保护自然生效。
- 知识关联网络：把 session 新入库的 memory_id 与检索到的相关记忆建 memory_relations 边。

设计约束：
- L0/L1 永不因学习改变（propose_change 已经拒绝 L0，L1 一律挂起）
- L3 小变化（单次 delta≤0.15*0.20→0.03）自动应用
- 关联边是启发式（共享关键词），不做 embedding（零依赖）
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from blackbox.blackbox_manager import BlackboxManager
from core.utils import now_iso
from memory.memory_manager import MemoryManager


# L3 偏好关键词映射：topic 里出现相关词 → 匹配到对应 preference key
L3_KEYWORD_MAP: dict[str, list[str]] = {
    "quiet_reflection": ["文学", "诗", "散文", "哲学", "冥想", "静思", "内心", "沉思",
                          "literature", "philosophy", "meditation", "quiet"],
    "detailed_explanation": ["科学", "物理", "化学", "生物", "原理", "机制", "量子", "理论",
                              "science", "physics", "theory", "mechanism", "detailed"],
    "creative_expression": ["艺术", "音乐", "绘画", "设计", "创作", "表达", "诗", "写作",
                             "art", "music", "design", "creative", "poem"],
    "structure": ["数学", "逻辑", "系统", "结构", "架构", "模式", "规律",
                  "math", "logic", "system", "structure", "pattern"],
    "novelty": ["宇宙", "星空", "天体", "未知", "探索", "新", "前沿", "突破性",
                "universe", "space", "novel", "discovery", "frontier"],
}

# 单次学习成功的 delta：每次 +0.1（alpha=0.15 → proposed_delta=0.015，远低于 L3 limit=0.20）
SINGLE_SUCCESS_DELTA = 0.1


class LearningIntegration:
    """把学习成果连接到人格层和知识网络的胶水模块。"""

    def __init__(
        self,
        db: Any,
        memory: MemoryManager,
        blackbox: BlackboxManager,
    ) -> None:
        self.db = db
        self.memory = memory
        self.blackbox = blackbox
        self._propose_personality_change: Any | None = None
        self._write_guard: Callable[[], AbstractContextManager[bool]] | None = None

    def set_proposal_handler(self, handler: Any) -> None:
        self._propose_personality_change = handler

    def set_write_guard(self, handler: Callable[[], AbstractContextManager[bool]]) -> None:
        self._write_guard = handler

    @contextmanager
    def _write_section(self) -> Iterator[bool]:
        if self._write_guard is None:
            yield True
            return
        with self._write_guard() as allowed:
            yield allowed

    # ============================================================
    # 入口：session 成功后调用
    # ============================================================

    def on_session_success(self, session_id: str) -> dict[str, Any]:
        """session 三级验证全过（DONE）→ 知识建边 + 人格联动。"""
        with self._write_section() as allowed:
            if not allowed:
                return {"error": "重要写入已暂停，学习联动未执行"}
            with self.db.transaction():
                session = self.db.query_one(
                    "SELECT * FROM learning_sessions WHERE session_id = ?", (session_id,)
                )
                if not session:
                    return {"error": "session 不存在"}
                if session["status"] != "DONE" or int(session["verification_count"]) < 3:
                    return {"error": "session 未完成三级验证", "status": session["status"],
                            "verification_count": session["verification_count"]}

                topic = session["topic"]
                memory_id = session["memory_id"]

                result: dict[str, Any] = {"topic": topic, "memory_id": memory_id}
                result["relations"] = self._build_knowledge_links(memory_id, topic)
                result["personality"] = self._personality_influence(topic)

                self.blackbox.record(
                    "learning_integration_applied",
                    actor="learning",
                    summary=f"学习成功联动：{topic[:40]} → 建 {len(result['relations'])} 条边 / 影响 {len(result['personality'])} 个偏好",
                    decision="INTEGRATED",
                    risk=0.15,
                    payload={
                        "session_id": session_id,
                        "memory_id": memory_id,
                        "relations_built": len(result["relations"]),
                        "personality_changes": len(result["personality"]),
                    },
                )
                return result

    # ============================================================
    # 知识关联网络
    # ============================================================

    def _build_knowledge_links(self, memory_id: str, topic: str) -> list[dict[str, Any]]:
        """把新入库记忆与现有相关记忆建 RELATED 边。"""
        if not memory_id:
            return []
        # 用 topic 做搜索（零依赖、关键词匹配足够）
        related = self.memory.search(topic, limit=3)
        built: list[dict[str, Any]] = []
        for item in related:
            if item.memory.id == memory_id:
                continue
            weight = round(min(item.score, 0.9), 3)
            try:
                self.memory.link(
                    memory_id, item.memory.id, "RELATED", weight=weight
                )
                built.append({"to": item.memory.id, "weight": weight, "score": item.score})
            except Exception:
                # 去重容忍：同一条边可能之前就存在
                try:
                    self.memory.link(
                        item.memory.id, memory_id, "RELATED", weight=weight
                    )
                    built.append({"to": item.memory.id, "weight": weight, "score": item.score})
                except Exception:
                    pass
        return built

    # ============================================================
    # 兴趣-人格联动
    # ============================================================

    def _personality_influence(self, topic: str) -> list[dict[str, Any]]:
        """topic 匹配 L3 preferences → 统一审判入口。"""
        matched_keys = self._match_l3_preferences(topic)
        applied: list[dict[str, Any]] = []
        for key in matched_keys:
            try:
                if self._propose_personality_change is None:
                    raise RuntimeError("学习联动未接入统一人格审判入口")
                result = self._propose_personality_change(
                    "L3", key, SINGLE_SUCCESS_DELTA,
                    reason=f"学习成功：完成关于「{topic[:30]}」的三级验证",
                    independent_sources=1,
                )
                judgment = result.get("judgment") or {}
                if not result.get("applied") and judgment.get("recommendation") == "block":
                    applied.append({
                        "key": key,
                        "status": "BLOCKED",
                        "judgment": judgment,
                    })
                    continue
                change = result.get("change") or {}
                applied.append({
                    "key": key,
                    "change_id": change.get("change_id"),
                    "delta": change.get("delta"),
                    "status": change.get("status"),
                    "requires_review": change.get("requires_review"),
                    "judgment": judgment,
                })
            except Exception as exc:
                applied.append({"key": key, "error": str(exc)})
        return applied

    @staticmethod
    def _match_l3_preferences(topic: str) -> list[str]:
        """topic 里出现关键词 → 匹配到 L3 key。"""
        topic_lower = topic.lower()
        matched: list[str] = []
        for key, words in L3_KEYWORD_MAP.items():
            if any(w.lower() in topic_lower for w in words):
                matched.append(key)
        return matched

    # ============================================================
    # 查询门面（用于前端展示知识网络）
    # ============================================================

    def knowledge_graph(self, topic: str, limit_per_mem: int = 5) -> dict[str, Any]:
        """查询 topic 相关的知识子图（新入库 + 关联边）。"""
        related = self.memory.search(topic, limit=8)
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in related:
            mid = item.memory.id
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            nodes.append({
                "id": mid,
                "content": item.memory.content[:80],
                "source_type": item.memory.source_type,
                "score": round(item.score, 3),
            })
            # 这个节点的关联边
            rels = self.memory.related(mid)
            for rel in rels[:limit_per_mem]:
                edges.append({
                    "from": rel["from_id"],
                    "to": rel["to_id"],
                    "type": rel["relation_type"],
                    "weight": rel["weight"],
                })
        return {"nodes": nodes, "edges": edges}
