"""学习预算控制器（阶段 2，方案第十二条）。

三层预算：
1. 全局每日验证轮次（默认 6）—— 与阶段 1 的每日立项预算 3 配对，
   每个学习目标平均最多跑 2 轮验证；
2. 单目标最大尝试轮次（默认 3）—— 防止一条知识反复折腾；
3. 单目标外部调用上限（默认 2）—— 外部资源逐次授权，控制成本。

触发自动暂停 / 放弃的条件：
- 连续 2 次验证失败 → 自动暂停（标记 PAUSED）；
- 连续 2 个预算周期（按自然日算）无进展 → 状态标 NEEDS_REVIEW，主体决定是否放弃；
- 全局预算耗尽 → 不再开启新 session，已有 session 继续。
"""
from __future__ import annotations

from typing import Any

from core.utils import now_iso

# ---- 全局预算参数 ----
DAILY_VERIFICATION_LIMIT = 6      # 每日总验证轮次上限
CONSECUTIVE_FAIL_PAUSE = 2        # 连续失败多少次自动暂停
STAGNATION_DAYS_TO_REVIEW = 2     # 连续几天无进展 → 建议放弃

# ---- 单目标默认值（写入 learning_sessions 表的初始值） ----
DEFAULT_BUDGET_ATTEMPTS = 3       # 单目标最大尝试轮次
DEFAULT_BUDGET_EXTERNAL = 2       # 单目标外部调用上限


class LearningBudget:
    """预算控制器：全局每日 + 单目标 + 失败自动闸门。"""

    def __init__(self, db: Any) -> None:
        self.db = db

    # ---------- 全局每日预算 ----------

    def daily_remaining(self) -> int:
        """今天还能跑多少轮验证（跨所有 session）。"""
        today = now_iso()[:10]
        row = self.db.query_one(
            "SELECT COUNT(*) AS n FROM learning_sessions "
            "WHERE updated_at LIKE ? AND status IN ('ACTIVE', 'PAUSED')",
            (today + "%",),
        )
        # 用 total_attempts 的日增量近似：更精确的实现需要单独的 budget 表，
        # 这里保持零依赖，用已更新 session 数作为近似（宽松）
        if not row:
            return DAILY_VERIFICATION_LIMIT
        # 更准确的：直接数今天所有 session 行的 verification_count 增量太麻烦，
        # 简单做法 = 每天最多新开 DAILY_VERIFICATION_LIMIT / 2 个 session 的 stage 推进
        used = int(row["n"])
        return max(0, DAILY_VERIFICATION_LIMIT - used * 2)

    def can_start_new_session(self) -> bool:
        return self.daily_remaining() >= 2

    # ---------- 单目标预算检查 ----------

    def check_session_budget(self, session: dict[str, Any]) -> dict[str, Any]:
        """检查 session 是否还有预算。返回 {ok, reason}。"""
        # 外部调用
        if int(session.get("external_calls", 0)) >= int(session.get("budget_external", DEFAULT_BUDGET_EXTERNAL)):
            return {"ok": False, "reason": "EXTERNAL_BUDGET_EXHAUSTED"}
        # 总尝试次数
        if int(session.get("total_attempts", 0)) >= int(session.get("budget_attempts", DEFAULT_BUDGET_ATTEMPTS)):
            return {"ok": False, "reason": "ATTEMPT_BUDGET_EXHAUSTED"}
        return {"ok": True}

    def increment_attempt(self, session_id: str, *, external: bool = False) -> None:
        stamp = now_iso()
        if external:
            self.db.execute(
                "UPDATE learning_sessions SET external_calls = external_calls + 1, "
                "total_attempts = total_attempts + 1, updated_at = ? WHERE session_id = ?",
                (stamp, session_id),
            )
        else:
            self.db.execute(
                "UPDATE learning_sessions SET total_attempts = total_attempts + 1, "
                "updated_at = ? WHERE session_id = ?",
                (stamp, session_id),
            )

    def register_fail(self, session_id: str) -> dict[str, Any]:
        """登记一次验证失败，连续达到阈值 → 返回 should_pause=True。"""
        stamp = now_iso()
        row = self.db.query_one(
            "SELECT fail_count FROM learning_sessions WHERE session_id = ?",
            (session_id,),
        )
        if not row:
            return {"should_pause": False}
        new_count = int(row["fail_count"]) + 1
        self.db.execute(
            "UPDATE learning_sessions SET fail_count = ?, updated_at = ? "
            "WHERE session_id = ?",
            (new_count, stamp, session_id),
        )
        should_pause = new_count >= CONSECUTIVE_FAIL_PAUSE
        return {"should_pause": should_pause, "fail_count": new_count}

    def reset_fail_count(self, session_id: str) -> None:
        self.db.execute(
            "UPDATE learning_sessions SET fail_count = 0, updated_at = ? "
            "WHERE session_id = ?",
            (now_iso(), session_id),
        )

    # ---------- 停滞检测（无进展 → 建议放弃） ----------

    def find_stagnant_sessions(self) -> list[dict[str, Any]]:
        """连续 N 天无进展的 ACTIVE session 列表。"""
        rows = self.db.query(
            "SELECT * FROM learning_sessions WHERE status = 'ACTIVE' "
        )
        stagnant: list[dict[str, Any]] = []
        for r in rows:
            days_gap = self._days_between(r["updated_at"], now_iso())
            if days_gap >= STAGNATION_DAYS_TO_REVIEW:
                stagnant.append(dict(r))
        return stagnant

    @staticmethod
    def _days_between(iso_a: str, iso_b: str) -> int:
        from datetime import datetime
        try:
            a = datetime.fromisoformat(iso_a[:19])
            b = datetime.fromisoformat(iso_b[:19])
            return (b - a).days
        except (ValueError, TypeError):
            return 0
