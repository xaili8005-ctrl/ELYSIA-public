"""日常相处人格渐进演化（L2/L3）。

在睡眠整合或显式反思时，基于近期未处理的用户对话记录，
温和微调 L2 性格特征与 L3 个人偏好；绝不触碰 L0/L1。
"""
from __future__ import annotations

from typing import Any

from blackbox.blackbox_manager import BlackboxManager
from core.utils import json_loads
from personality.personality_manager import PersonalityManager
from storage.database import Database

DEFAULT_MIN_USER_TURNS = 5
MAX_CHANGES_PER_CYCLE = 2

INTERACTION_SIGNALS: tuple[tuple[str, str, float, tuple[str, ...], str], ...] = (
    ("L2", "playfulness", 0.06, ("哈哈", "笑死", "撒娇", "气鼓鼓", "哼", "可爱", "哄", "抱抱", "~", "～"), "轻松打趣与撒娇互动"),
    ("L2", "warmth", 0.06, ("谢谢", "辛苦", "抱抱", "喜欢", "陪", "温暖", "开心", "想你"), "温暖陪伴与亲近互动"),
    ("L2", "reflectiveness", 0.06, ("觉得", "意义", "难过", "压力", "迷茫", "其实", "反思", "心里"), "深度倾诉与反思交流"),
    ("L2", "patience", 0.06, ("累", "烦", "难受", "慢慢", "倾诉", "听我说", "委屈"), "情绪倾听与耐心陪伴"),
    ("L2", "curiosity", 0.06, ("为什么", "好奇", "怎么回事", "探索", "新奇", "原来"), "好奇探索类交流"),
    ("L2", "assertiveness", 0.06, ("你觉得呢", "你怎么看", "观点", "主见", "不同意", "反驳"), "表达独立观点与讨论"),
    ("L3", "quiet_reflection", 0.05, ("诗", "散文", "哲学", "安静", "静一静", "内心", "体会"), "安静体悟类交流"),
    ("L3", "detailed_explanation", 0.05, ("详细", "原理", "机制", "为什么", "展开", "具体说说"), "深入解释类交流"),
    ("L3", "creative_expression", 0.05, ("故事", "画", "音乐", "想象", "脑洞", "创作", "浪漫"), "创意表达类交流"),
    ("L3", "structure", 0.05, ("架构", "代码", "配置", "逻辑", "步骤", "方案", "对比"), "结构化与技术讨论"),
    ("L3", "novelty", 0.05, ("新", "未知", "前沿", "宇宙", "奇思妙想", "尝试"), "新奇事物探索"),
)


class InteractionPersonalityEvolver:
    """基于日常对话互动的 L2/L3 渐进演化器。"""

    def __init__(
        self,
        db: Database,
        personality: PersonalityManager,
        blackbox: BlackboxManager | None = None,
    ) -> None:
        self.db = db
        self.personality = personality
        self.blackbox = blackbox

    _WATERMARK_KEY = "interaction_personality_last_rowid"

    def _last_processed_rowid(self) -> int:
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS evolution_state ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        row = self.db.query_one(
            "SELECT value FROM evolution_state WHERE key = ?",
            (self._WATERMARK_KEY,),
        )
        if not row:
            return 0
        try:
            return max(0, int(row["value"]))
        except (TypeError, ValueError):
            return 0

    def _save_processed_rowid(self, last_rowid: int) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO evolution_state (key, value) VALUES (?, ?)",
            (self._WATERMARK_KEY, str(int(last_rowid))),
        )

    def reflect(
        self,
        *,
        min_user_turns: int = DEFAULT_MIN_USER_TURNS,
        max_changes: int = MAX_CHANGES_PER_CYCLE,
        limit: int = 40,
    ) -> dict[str, Any]:
        """扫描自上次反思以来的用户对话，对命中最多的 1~2 个 L2/L3 维度做微调。"""
        watermark = self._last_processed_rowid()
        rows = self.db.query(
            "SELECT rowid, content FROM conversation_records "
            "WHERE role = 'user' AND rowid > ? "
            "AND COALESCE(json_extract(metadata, '$.display_only'), 0) = 0 "
            "ORDER BY rowid ASC LIMIT ?",
            (watermark, max(1, int(limit))),
        )
        turns_seen = len(rows)
        if turns_seen < max(1, int(min_user_turns)):
            return {
                "evolved": False,
                "reason": "insufficient_turns",
                "turns_seen": turns_seen,
                "changes": [],
            }

        first_rowid = int(rows[0]["rowid"])
        last_rowid = int(rows[-1]["rowid"])
        min_hits = 1 if min_user_turns <= 2 else 2

        scored: list[tuple[int, str, str, float, str]] = []
        for layer, key, delta, keywords, label in INTERACTION_SIGNALS:
            hits = sum(
                1
                for row in rows
                if any(kw in (row["content"] or "") for kw in keywords)
            )
            if hits >= min_hits:
                scored.append((hits, layer, key, delta, label))

        scored.sort(key=lambda item: item[0], reverse=True)
        selected = scored[: max(0, int(max_changes))]

        changes: list[dict[str, Any]] = []
        for hits, layer, key, delta, label in selected:
            change = self.personality.propose_change(
                layer,
                key,
                delta,
                reason=f"日常相处反思：{label}（{hits}/{turns_seen}轮）",
                evidence=f"conversation_rowid:{first_rowid}..{last_rowid}",
            )
            changes.append(change)

        self._save_processed_rowid(last_rowid)
        if self.blackbox is not None:
            self.blackbox.record(
                "interaction_personality_evolution",
                actor="elysia",
                summary=(
                    f"日常相处反思：处理 {turns_seen} 条对话，微调 {len(changes)} 个维度"
                    if changes
                    else f"日常相处反思：处理 {turns_seen} 条对话，暂无需调整"
                ),
                decision="APPLIED" if changes else "NOOP",
                risk="low",
                payload={
                    "last_rowid": last_rowid,
                    "turns_seen": turns_seen,
                    "changes": [
                        {
                            "change_id": item["change_id"],
                            "layer": item["layer"],
                            "key": item["key"],
                            "delta": item["delta"],
                            "status": item["status"],
                        }
                        for item in changes
                    ],
                },
            )

        return {
            "evolved": bool(changes),
            "turns_seen": turns_seen,
            "last_rowid": last_rowid,
            "changes": changes,
        }
