"""自主目标与发展系统（说明书 9、39 节）。

目标形成 -> 价值/风险评估 -> 权限与资源检查 -> 计划 -> 执行 -> 评估 -> 经验。
涉及购买/订阅/付费资源必须先取得用户明确授权。
"""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from action.action_manager import ActionManager
from core.utils import hash_payload, json_dumps, json_loads, new_id, now, now_iso, parse_iso
from memory.memory_manager import MemoryManager
from memory.memory_types import MemoryCandidate, MemoryType, SourceType
from storage.database import Database, migrate_goal_columns

GOAL_KINDS = {"core", "long_term", "temporary"}
EXECUTABLE_GOAL_STATUSES = {"PLANNED", "PARTIAL"}
EXECUTION_LEASE_SECONDS = 30.0
EXECUTION_LEASE_RENEW_SECONDS = 10.0


@dataclass(slots=True)
class Goal:
    goal_id: str
    title: str
    description: str
    kind: str
    status: str
    value_score: float
    risk_score: float
    requires_payment: bool
    plan: list[dict[str, Any]]
    progress: float
    created_at: str
    updated_at: str
    user_authorized: bool = False
    authorized_at: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "Goal":
        data = dict(row)
        return cls(
            goal_id=data["goal_id"],
            title=data["title"],
            description=data.get("description") or "",
            kind=data["kind"],
            status=data["status"],
            value_score=float(data["value_score"]),
            risk_score=float(data["risk_score"]),
            requires_payment=bool(data["requires_payment"]),
            plan=json_loads(data.get("plan"), []),
            progress=float(data["progress"]),
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            user_authorized=bool(data.get("user_authorized", 0)),
            authorized_at=data.get("authorized_at"),
        )


class DevelopmentPlanner:
    def plan(self, title: str, description: str) -> list[dict[str, Any]]:
        return [
            {
                "title": "检索现有知识",
                "tool": "knowledge_lookup",
                "arguments": {"query": title},
            },
            {
                "title": "整理学习笔记",
                "tool": "note_write",
                "arguments": {"content": f"目标：{title}\n{description}"},
            },
        ]


class ProgressEvaluator:
    def evaluate(self, goal: Goal, results: list[dict[str, Any]]) -> dict[str, Any]:
        successes = sum(
            1 for item in results if item.get("ok") and not item.get("placeholder")
        )
        progress = successes / max(1, len(results))
        return {
            "goal_id": goal.goal_id,
            "progress": progress,
            "successes": successes,
            "total": len(results),
            "complete": progress >= 1.0,
        }


class KnowledgeGapDetector:
    def discover(self, memory: MemoryManager) -> list[dict[str, Any]]:
        gaps: list[dict[str, Any]] = []
        for item in memory.list(limit=100, mem_type=MemoryType.SEMANTIC.value):
            if item.confidence < 0.5:
                gaps.append(
                    {
                        "topic": item.summary or item.preview(60),
                        "reason": "语义记忆置信度较低，存在知识缺口",
                    }
                )
        return gaps[:5]


class LearningManager:
    def __init__(self, goals: "GoalManager") -> None:
        self.goals = goals

    def create_learning_goal(self, topic: str) -> dict[str, Any]:
        return self.goals.create_goal(
            f"学习：{topic}", f"围绕 {topic} 进行自主知识整理与评估。",
            kind="temporary", value_score=0.6, risk_score=0.2,
        )


class GoalManager:
    EXECUTION_LEASE_SECONDS = EXECUTION_LEASE_SECONDS
    EXECUTION_LEASE_RENEW_SECONDS = EXECUTION_LEASE_RENEW_SECONDS

    def __init__(
        self, db: Database, memory: MemoryManager, action: ActionManager,
    ) -> None:
        self.db = db
        self.memory = memory
        self.action = action
        self.planner = DevelopmentPlanner()
        self.evaluator = ProgressEvaluator()
        self.gap_detector = KnowledgeGapDetector()
        self.learning = LearningManager(self)
        self._ensure_goal_columns()

    def _ensure_goal_columns(self) -> None:
        with self.db.locked():
            migrate_goal_columns(self.db._conn)

    def _lease_expiry(self) -> str:
        return (
            now() + timedelta(seconds=self.EXECUTION_LEASE_SECONDS)
        ).isoformat(timespec="microseconds")

    def _renew_execution_lease(self, goal_id: str, owner: str) -> None:
        stamp = now_iso(timespec="microseconds")
        with self.db.transaction(immediate=True):
            renewed = self.db.execute(
                "UPDATE goals SET execution_lease_until = ?, updated_at = ? "
                "WHERE goal_id = ? AND status = 'EXECUTING' "
                "AND execution_lease_owner = ? AND execution_lease_until > ?",
                (self._lease_expiry(), stamp, goal_id, owner, stamp),
            )
            if renewed.rowcount != 1:
                raise RuntimeError("目标执行租约已失效")

    def _release_execution_lease(
        self, goal_id: str, owner: str, *, status: str = "PARTIAL"
    ) -> bool:
        with self.db.transaction(immediate=True):
            released = self.db.execute(
                "UPDATE goals SET status = ?, execution_lease_owner = NULL, "
                "execution_lease_until = NULL, updated_at = ? "
                "WHERE goal_id = ? AND status = 'EXECUTING' AND execution_lease_owner = ?",
                (status, now_iso(), goal_id, owner),
            )
            return released.rowcount == 1

    def recover_expired_executions(self) -> list[str]:
        stamp = now()
        stamp_iso = stamp.isoformat(timespec="microseconds")
        recovered: list[str] = []
        with self.db.transaction(immediate=True):
            rows = self.db.query(
                "SELECT goal_id, execution_lease_owner, execution_lease_until "
                "FROM goals WHERE status = 'EXECUTING'"
            )
            for row in rows:
                lease_until = row["execution_lease_until"]
                if lease_until and parse_iso(lease_until) > stamp:
                    continue
                updated = self.db.execute(
                    "UPDATE goals SET status = 'PARTIAL', execution_lease_owner = NULL, "
                    "execution_lease_until = NULL, updated_at = ? "
                    "WHERE goal_id = ? AND status = 'EXECUTING' "
                    "AND execution_lease_owner IS ? AND execution_lease_until IS ?",
                    (stamp_iso, row["goal_id"], row["execution_lease_owner"], lease_until),
                )
                if updated.rowcount == 1:
                    recovered.append(row["goal_id"])
        return recovered

    def _start_lease_renewal(
        self, goal_id: str, owner: str
    ) -> tuple[threading.Event, threading.Thread]:
        stop = threading.Event()

        def renew() -> None:
            while not stop.wait(self.EXECUTION_LEASE_RENEW_SECONDS):
                try:
                    self._renew_execution_lease(goal_id, owner)
                except RuntimeError:
                    return
                except sqlite3.OperationalError:
                    continue

        worker = threading.Thread(
            target=renew, name=f"goal-lease-{owner}", daemon=True
        )
        worker.start()
        return stop, worker

    @staticmethod
    def _prepare_plan(plan: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
        prepared: list[dict[str, Any]] = []
        changed = False
        for raw_step in plan:
            step = dict(raw_step)
            if step.get("status") not in {"pending", "completed"}:
                step["status"] = "pending"
                changed = True
            if not step.get("idempotency_key"):
                step["idempotency_key"] = new_id("goalstep")
                changed = True
            prepared.append(step)
        return prepared, changed

    @staticmethod
    def _checkpoint_outcome(outcome: dict[str, Any]) -> dict[str, Any]:
        try:
            json_dumps(outcome)
        except (TypeError, ValueError, OverflowError):
            return {
                "step": str(outcome.get("step", "")),
                "ok": bool(outcome.get("ok")),
                "placeholder": bool(outcome.get("placeholder")),
                "idempotency_key": outcome.get("idempotency_key"),
                "error": str(outcome.get("error", ""))[:500],
                "result": str(outcome.get("result", ""))[:500],
            }
        return outcome

    def _checkpoint_step(
        self, goal_id: str, owner: str, step: dict[str, Any], outcome: dict[str, Any]
    ) -> None:
        stamp = now_iso(timespec="microseconds")
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT plan FROM goals WHERE goal_id = ? AND status = 'EXECUTING' "
                "AND execution_lease_owner = ? AND execution_lease_until > ?",
                (goal_id, owner, stamp),
            )
            if row is None:
                raise RuntimeError("目标执行状态已变更，拒绝写入步骤检查点")
            plan = json_loads(row["plan"], [])
            for current in plan:
                if current.get("idempotency_key") != step.get("idempotency_key"):
                    continue
                current["attempts"] = int(current.get("attempts", 0)) + 1
                stored_outcome = self._checkpoint_outcome(outcome)
                current["last_result"] = stored_outcome
                if outcome.get("ok") and not outcome.get("placeholder"):
                    current["status"] = "completed"
                    current["result"] = stored_outcome
                else:
                    current["status"] = "pending"
                self.db.execute(
                    "UPDATE goals SET plan = ?, updated_at = ? WHERE goal_id = ?",
                    (json_dumps(plan), now_iso(), goal_id),
                )
                return
            raise RuntimeError("步骤幂等键未出现在目标计划中")

    def create_goal(
        self, title: str, description: str = "", *, kind: str = "temporary",
        value_score: float = 0.5, risk_score: float = 0.3,
        requires_payment: bool = False, user_authorized: bool = False,
    ) -> dict[str, Any]:
        if kind not in GOAL_KINDS:
            raise ValueError("未知目标类型")
        authorized = bool(requires_payment and user_authorized)
        status = "PLANNED" if authorized or not requires_payment else "WAITING_AUTHORIZATION"
        goal_id = new_id("goal")
        plan = self.planner.plan(title, description)
        stamp = now_iso()
        self.db.execute(
            """
            INSERT INTO goals
            (goal_id, title, description, kind, status, value_score, risk_score,
             requires_payment, plan, progress, created_at, updated_at,
             user_authorized, authorized_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?)
            """,
            (
                goal_id, title, description, kind, status, value_score, risk_score,
                1 if requires_payment else 0, json_dumps(plan), stamp, stamp,
                1 if authorized else 0, stamp if authorized else None,
            ),
        )
        return self.get(goal_id)

    def get(self, goal_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM goals WHERE goal_id = ?", (goal_id,))
        if not row:
            raise KeyError(goal_id)
        goal = Goal.from_row(row)
        return {
            "goal_id": goal.goal_id,
            "title": goal.title,
            "description": goal.description,
            "kind": goal.kind,
            "status": goal.status,
            "value_score": goal.value_score,
            "risk_score": goal.risk_score,
            "requires_payment": goal.requires_payment,
            "user_authorized": goal.user_authorized,
            "authorized_at": goal.authorized_at,
            "plan": goal.plan,
            "progress": goal.progress,
            "created_at": goal.created_at,
        }

    def execute(self, goal_id: str, *, user_authorized: bool = False) -> dict[str, Any]:
        # 授权校验与 EXECUTING CAS 必须在同一写事务内，避免并发请求重复产生副作用。
        lease_owner = new_id("goalrun")
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT * FROM goals WHERE goal_id = ?", (goal_id,)
            )
            if not row:
                raise KeyError(goal_id)
            goal = Goal.from_row(row)
            if goal.status == "EXECUTING":
                lease_until = row["execution_lease_until"]
                if not lease_until or parse_iso(lease_until) <= now():
                    recovery_stamp = now_iso()
                    self.db.execute(
                        "UPDATE goals SET status = 'PARTIAL', "
                        "execution_lease_owner = NULL, execution_lease_until = NULL, "
                        "updated_at = ? WHERE goal_id = ?",
                        (recovery_stamp, goal_id),
                    )
                    row = self.db.query_one(
                        "SELECT * FROM goals WHERE goal_id = ?", (goal_id,)
                    )
                    goal = Goal.from_row(row)
            if goal.status not in EXECUTABLE_GOAL_STATUSES and not (
                goal.status == "WAITING_AUTHORIZATION" and goal.requires_payment
            ):
                return {
                    "executed": False,
                    "reason": f"目标状态 {goal.status} 不允许执行",
                    "goal": self.get(goal_id),
                }

            action_authorized = goal.user_authorized or bool(user_authorized)
            authorized = goal.user_authorized or (
                goal.requires_payment and bool(user_authorized)
            )
            if goal.requires_payment and not authorized:
                self.db.execute(
                    "UPDATE goals SET status = 'WAITING_AUTHORIZATION', updated_at = ? "
                    "WHERE goal_id = ?",
                    (now_iso(), goal_id),
                )
                return {
                    "executed": False,
                    "reason": "涉及付费资源，必须先取得用户明确授权",
                    "goal": self.get(goal_id),
                }

            stamp = now_iso()
            if goal.requires_payment and user_authorized and not goal.user_authorized:
                self.db.execute(
                    "UPDATE goals SET user_authorized = 1, authorized_at = ?, "
                    "updated_at = ? WHERE goal_id = ?",
                    (stamp, stamp, goal_id),
                )
            if goal.status == "WAITING_AUTHORIZATION":
                self.db.execute(
                    "UPDATE goals SET status = 'PLANNED', updated_at = ? WHERE goal_id = ?",
                    (stamp, goal_id),
                )
            plan, plan_changed = self._prepare_plan(goal.plan)
            if plan_changed:
                self.db.execute(
                    "UPDATE goals SET plan = ?, updated_at = ? WHERE goal_id = ?",
                    (json_dumps(plan), stamp, goal_id),
                )
            goal.plan = plan
            claimed = self.db.execute(
                "UPDATE goals SET status = 'EXECUTING', execution_lease_owner = ?, "
                "execution_lease_until = ?, updated_at = ? "
                "WHERE goal_id = ? AND status IN ('PLANNED', 'PARTIAL')",
                (lease_owner, self._lease_expiry(), stamp, goal_id),
            )
            if claimed.rowcount != 1:
                current = self.get(goal_id)
                return {
                    "executed": False,
                    "reason": f"目标状态 {current['status']} 不允许重复执行",
                    "goal": current,
                }

        lease_stop, lease_worker = self._start_lease_renewal(goal_id, lease_owner)
        try:
            prior_results = [
                step["result"] for step in goal.plan
                if step.get("status") == "completed" and isinstance(step.get("result"), dict)
            ]
            pending_steps = [
                step for step in goal.plan if step.get("status") != "completed"
            ]
            try:
                results = self.action.execute_plan(
                    pending_steps, has_user_authorization=action_authorized,
                    on_step=lambda step, outcome: self._checkpoint_step(
                        goal_id, lease_owner, step, outcome
                    ),
                ) if pending_steps else []
            except Exception as exc:
                # 失败任务与回退状态同事务落库，并释放当前执行租约。
                failure_stamp = now_iso()
                with self.db.transaction(immediate=True):
                    self.db.execute(
                        "UPDATE goals SET status = 'PARTIAL', "
                        "execution_lease_owner = NULL, execution_lease_until = NULL, "
                        "updated_at = ? WHERE goal_id = ? AND status = 'EXECUTING' "
                        "AND execution_lease_owner = ?",
                        (failure_stamp, goal_id, lease_owner),
                    )
                    self.db.execute(
                        """
                        INSERT INTO tasks
                        (task_id, goal_id, title, status, result, created_at, updated_at)
                        VALUES (?, ?, ?, 'FAILED', ?, ?, ?)
                        """,
                        (
                            new_id("task"), goal_id, "目标执行异常",
                            str(exc)[:500], failure_stamp, failure_stamp,
                        ),
                    )
                raise

            evaluation = self.evaluator.evaluate(goal, prior_results + results)
            status = "COMPLETED" if evaluation["complete"] else "PARTIAL"
            stamp = now_iso()
            task_rows = [
                (
                    "task_" + hash_payload([goal_id, result["idempotency_key"]])
                    if result.get("idempotency_key") else new_id("task"),
                    goal_id, result.get("step", ""),
                    "DONE" if result.get("ok") and not result.get("placeholder") else "FAILED",
                    str(result)[:500], stamp, stamp,
                )
                for result in prior_results + results
            ]
            # 最终状态与全部任务记录原子提交；任一写入失败都退回可重试状态。
            try:
                with self.db.transaction(immediate=True):
                    finished = self.db.execute(
                        "UPDATE goals SET status = ?, progress = ?, "
                        "execution_lease_owner = NULL, execution_lease_until = NULL, "
                        "updated_at = ? WHERE goal_id = ? AND status = 'EXECUTING' "
                        "AND execution_lease_owner = ?",
                        (status, evaluation["progress"], stamp, goal_id, lease_owner),
                    )
                    if finished.rowcount != 1:
                        raise RuntimeError("目标执行状态已变更，拒绝写入重复任务账本")
                    self.db.executemany(
                        """
                        INSERT INTO tasks
                        (task_id, goal_id, title, status, result, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(task_id) DO UPDATE SET
                        title = excluded.title, status = excluded.status,
                        result = excluded.result, updated_at = excluded.updated_at
                        """,
                        task_rows,
                    )
            except BaseException:
                try:
                    self._release_execution_lease(goal_id, lease_owner)
                except Exception:
                    pass
                raise
            executed = evaluation["successes"] > 0
            if executed:
                self._record_experience(goal, evaluation)
            result = {
                "executed": executed,
                "goal": self.get(goal_id),
                "evaluation": evaluation,
                "results": results,
            }
            if not executed:
                result["reason"] = "没有产生真实执行结果"
            return result
        finally:
            lease_stop.set()
            lease_worker.join(timeout=2)

    def _record_experience(self, goal: Goal, evaluation: dict[str, Any]) -> None:
        self.memory.write(
            MemoryCandidate(
                content=(
                    f"自主目标「{goal.title}」执行结果：进度 "
                    f"{evaluation['progress']:.0%}，成功 "
                    f"{evaluation['successes']}/{evaluation['total']} 步。"
                ),
                mem_type=MemoryType.EXPERIENCE.value,
                source_type=SourceType.SYSTEM_INFERENCE.value,
                summary=f"目标复盘：{goal.title}",
                importance=0.5,
                context_score=0.5,
                stability=0.4,
                personal=0.4,
                quality=0.5,
                tags=["goal_review"],
            )
        )

    def discover(self) -> list[dict[str, Any]]:
        return self.gap_detector.discover(self.memory)

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT goal_id FROM goals ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        return [self.get(row["goal_id"]) for row in rows]
