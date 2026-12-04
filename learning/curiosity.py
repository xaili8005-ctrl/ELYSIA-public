"""自主目标与发展系统的学习环扩展（P0 阶段 1，见 docs/自主学习机制方案.md）。

学习环：缺口信号 -> 好奇队列 -> 主体审议（预算/情绪门控）-> 学习目标立项。
原则：
- 学习是主体自主行为：用户可建议、可否决外部资源，但不能命令主体学什么。
- 防无限循环：同主题重复入队按指数衰减降权；每日立项预算；并发上限；
  情绪压力过高时暂停。
- 全程黑匣留痕。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from blackbox.blackbox_manager import BlackboxManager
from config.personality_config import PREFERENCES
from core.utils import new_id, now_iso, truncate
from emotion.emotion_manager import EmotionManager
from goals.goal_manager import GoalManager

# 方案确认的预算参数（决策点 2：每日 3 次；并发 ≤2）
DAILY_LEARNING_LIMIT = 3
CONCURRENT_LEARNING_LIMIT = 2
STRESS_PAUSE_THRESHOLD = 0.6
PUBLIC_RESEARCH_SOURCE = "user_public_research"

# 优先级权重（方案 1：新颖 0.3 / 偏好 0.3 / 唤醒 0.2 / 可达 0.2）
W_NOVELTY, W_PREFERENCE, W_AROUSAL, W_REACH = 0.3, 0.3, 0.2, 0.2
REPEAT_DECAY = 0.7  # 同一缺口无进展重复入队的降权系数


@dataclass(slots=True)
class CuriosityItem:
    item_id: str
    topic: str
    reason: str
    source: str
    priority: float
    attempts: int
    status: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> "CuriosityItem":
        return cls(
            item_id=row["item_id"],
            topic=row["topic"],
            reason=row["reason"],
            source=row["source"],
            priority=float(row["priority"]),
            attempts=int(row["attempts"]),
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class CuriosityQueue:
    """好奇队列：知识缺口候选的收集、评分、去重衰减与自主立项。"""

    def __init__(
        self,
        db: Any,
        goals: GoalManager,
        emotion: EmotionManager,
        blackbox: BlackboxManager,
        *,
        session_manager: Any = None,
    ) -> None:
        self.db = db
        self.goals = goals
        self.emotion = emotion
        self.blackbox = blackbox
        self.session_manager = session_manager

    # ---------- 信号通道 1：对话不确定性 ----------

    def observe_dialogue(self, text: str, cognition_result: Any) -> dict[str, Any] | None:
        """对话产生不确定性信号时登记缺口（不打断对话本身）。

        认知层区分知识不足、回忆证据不足、需要澄清和解析故障。
        只有知识不足进入普通学习候选队列。
        """
        if cognition_result.uncertainty_reason != "insufficient_knowledge":
            return None
        topic = self._clean_topic(text)
        return self.enqueue(
            topic,
            reason="对话中出现当前无法确定回答的问题（知识缺口）",
            source="dialogue_uncertainty",
        )

    @staticmethod
    def _clean_topic(text: str) -> str:
        """去掉客套尾巴与标点，让立项标题干净可读。"""
        import re

        topic = re.sub(r"(我很?想了解|我很?想知道|请告诉我|麻烦你)[。.!！?？~～]*$", "", text)
        topic = re.sub(r"[。.!！?？~～\s]+$", "", topic)
        return truncate(topic.strip(), 40)

    # ---------- 信号通道 2：目标执行失败经验 ----------

    def observe_goal_result(self, goal: dict[str, Any], evaluation: dict[str, Any]) -> None:
        if goal.get("status") == "COMPLETED" or evaluation.get("complete"):
            return
        self.enqueue(
            truncate(goal.get("title", "未命名目标"), 40),
            reason=(
                f"目标执行未完成（进度 {evaluation.get('progress', 0):.0%}），"
                "可能缺少相关知识"
            ),
            source="goal_failure",
        )

    # ---------- 信号通道 3：既有缺口扫描 ----------

    def pull_from_gap_detector(self) -> int:
        """把 GoalManager 既有低置信扫描结果并入队列，返回新入队数。"""
        added = 0
        for gap in self.goals.discover():
            if self.enqueue(
                truncate(gap["topic"], 40),
                reason=gap.get("reason", "低置信知识"),
                source="gap_scan",
            ) is not None:
                added += 1
        return added

    # ---------- 入队（去重 + 指数衰减） ----------

    def enqueue(self, topic: str, *, reason: str, source: str) -> dict[str, Any] | None:
        topic = topic.strip()
        if not topic:
            return None
        row = self.db.query_one(
            "SELECT * FROM curiosity_queue WHERE topic = ? AND status = 'PENDING' "
            "AND (source = ?) = ?",
            (topic, PUBLIC_RESEARCH_SOURCE, source == PUBLIC_RESEARCH_SOURCE),
        )
        stamp = now_iso()
        if row:
            item = CuriosityItem.from_row(row)
            # 防无限循环：同主题无进展重复入队 → 优先级指数衰减
            new_priority = round(item.priority * REPEAT_DECAY, 4)
            self.db.execute(
                "UPDATE curiosity_queue SET attempts = attempts + 1, priority = ?, "
                "reason = ?, updated_at = ? WHERE item_id = ?",
                (new_priority, reason, stamp, item.item_id),
            )
            return {"item_id": item.item_id, "topic": topic,
                    "priority": new_priority, "decayed": True}
        item_id = new_id("cur")
        self.db.execute(
            """
            INSERT INTO curiosity_queue
            (item_id, topic, reason, source, priority, attempts, status,
             created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, 'PENDING', ?, ?)
            """,
            (item_id, topic, reason, source, self._score(topic), stamp, stamp),
        )
        self.blackbox.record(
            "curiosity_enqueued",
            actor="learning",
            summary=f"知识缺口入队：{topic}",
            decision="PENDING",
            risk=0.1,
            payload={"source": source, "reason": reason},
        )
        return {"item_id": item_id, "topic": topic, "priority": 0.0, "decayed": False}

    def _score(self, topic: str) -> float:
        """优先级 = 新颖×0.3 + L3偏好相关×0.3 + 情绪唤醒×0.2 + 可达×0.2。"""
        novelty = 0.6
        preference = max(
            (v for k, v in PREFERENCES.items() if k.rstrip("_") in topic.lower()),
            default=0.5,
        )
        arousal = float(self.emotion.current().arousal)
        reach = 0.5
        return round(
            W_NOVELTY * novelty + W_PREFERENCE * preference
            + W_AROUSAL * arousal + W_REACH * reach,
            4,
        )

    # ---------- 主体自主审议与立项 ----------

    def deliberate(self, *, public_web: bool = False) -> dict[str, Any]:
        """取最高优先级缺口，过预算与情绪门控后自主立项学习目标。"""
        row = self.db.query_one(
            "SELECT * FROM curiosity_queue WHERE status = 'PENDING' AND (source = ?) = ? "
            "ORDER BY priority DESC, created_at ASC, rowid ASC LIMIT 1",
            (PUBLIC_RESEARCH_SOURCE, public_web),
        )
        if not row:
            return {
                "decision": "NO_CANDIDATE",
                "narrative": "请先用 /research-topic 添加可联网的公开主题。"
                if public_web else "当前没有待探索的知识缺口。",
            }
        item = CuriosityItem.from_row(row)

        # 门控 1：情绪压力过高 → 暂停（防挫败循环）
        stress = float(self.emotion.current().stress)
        if stress >= STRESS_PAUSE_THRESHOLD:
            return {
                "decision": "PAUSED_STRESS",
                "narrative": f"当前压力偏高（{stress:.2f}），学习计划先放一放。",
                "topic": item.topic,
            }
        # 门控 2：每日立项预算
        today = now_iso()[:10]
        daily = self.db.query_one(
            "SELECT COUNT(*) AS n FROM goals WHERE title LIKE '学习：%' "
            "AND created_at LIKE ?",
            (today + "%",),
        )
        if daily and int(daily["n"]) >= DAILY_LEARNING_LIMIT:
            return {
                "decision": "BUDGET_EXHAUSTED",
                "narrative": f"今天已经立项 {daily['n']} 个学习目标，达到预算上限，"
                             "剩下的缺口先记在好奇队列里。",
                "topic": item.topic,
            }
        # 门控 3：并发学习目标上限
        active = self.db.query_one(
            "SELECT COUNT(*) AS n FROM goals WHERE title LIKE '学习：%' "
            "AND status IN ('PLANNED', 'PARTIAL')"
        )
        if active and int(active["n"]) >= CONCURRENT_LEARNING_LIMIT:
            return {
                "decision": "CONCURRENT_LIMIT",
                "narrative": "还有进行中的学习目标没完成，一次不贪多。",
                "topic": item.topic,
            }

        goal = self.goals.learning.create_learning_goal(item.topic)
        self.db.execute(
            "UPDATE curiosity_queue SET status = 'ADOPTED', updated_at = ? "
            "WHERE item_id = ?",
            (now_iso(), item.item_id),
        )
        session_info: dict[str, Any] | None = None
        if self.session_manager is not None:
            session_info = self.session_manager.create_session(
                item.topic, goal_id=goal["goal_id"], item_id=item.item_id,
                method="WEB_RESEARCH" if public_web else None,
            )
        self.blackbox.record(
            "learning_goal_created",
            actor="learning",
            summary=f"自主立项学习：{item.topic}",
            decision="ADOPTED",
            risk=0.2,
            payload={
                "goal_id": goal["goal_id"],
                "item_id": item.item_id,
                "session_id": session_info["session_id"] if session_info else None,
            },
        )
        result = {
            "decision": "ADOPTED",
            "topic": item.topic,
            "goal_id": goal["goal_id"],
            "narrative": f"我想学「{item.topic}」，因为{item.reason}。",
            "goal": goal,
            "reason": item.reason,
        }
        if session_info:
            result["session_id"] = session_info["session_id"]
        return result

    # ---------- 视图 ----------

    def overview(self, limit: int = 10) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT * FROM curiosity_queue ORDER BY "
            "CASE status WHEN 'PENDING' THEN 0 ELSE 1 END, priority DESC "
            "LIMIT ?",
            (limit,),
        )
        items = [CuriosityItem.from_row(r) for r in rows]
        return {
            "queue": [
                {
                    "topic": i.topic,
                    "reason": i.reason,
                    "source": i.source,
                    "priority": i.priority,
                    "attempts": i.attempts,
                    "status": i.status,
                }
                for i in items
            ],
            "budget": {
                "daily_limit": DAILY_LEARNING_LIMIT,
                "concurrent_limit": CONCURRENT_LEARNING_LIMIT,
                "stress_threshold": STRESS_PAUSE_THRESHOLD,
            },
        }
