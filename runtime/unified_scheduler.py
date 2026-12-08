"""Phase 5A isolated unified scheduler, shared budget & one-click stop.

Implements Roadmap Section 8.5A without modifying running services:
1. UnifiedTaskRecord connecting EventBus, Heartbeat, model accounting, and
   persistent frontend status snapshots.
2. Strict priority ordering:
   STOP_RESUME_CONTROL (0) > USER_EXPLICIT_TASK (10) > AUTHORIZED_GOAL_STEP (20)
   > BACKGROUND_LEARNING (30) > PROACTIVE_SPEAK (40).
   Model-heavy tasks enter a bounded priority queue so Heartbeat never blocks.
3. Explicit COMPANION vs TASK operating modes with conditional logged transitions;
   mode switches can NEVER expand tool permissions or external send scope.
4. Shared global daily budget with atomic pre-execution reservation (concurrent
   triggers cannot bypass caps — R05), per-kind concurrency caps, bounded retries
   with backoff (R03), deadlines, quiet hours (R06), and task_id / source_event
   deduplication.
5. One-click stop (`emergency_stop`):
   - Immediately increments `stop_generation`, persists `paused=True`, blocks new
     autonomous tasks and new external sends, and cancels queued/cancellable work.
   - Non-cancellable in-flight model calls finish safely, their tokens/cost ARE
     still accounted into the global budget ledger, and any follow-up external
     send is suppressed (`SUPPRESSED_AFTER_STOP` — R04).
6. Restart recovery & failure fallback:
   - Never re-sends expired proactive messages after restart.
   - On repeated/critical autonomous failure, disables autonomous background
     tasks (`autonomous_disabled=True`) while keeping controlled passive user
     replies (`USER_EXPLICIT_TASK`) available.
   - Frontend status snapshot is reconstructed from SQLite so WebSocket/network
     reconnects restore accurate state without guessing from transient pushes.
"""
from __future__ import annotations

import enum
import hashlib
import heapq
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Callable

from blackbox.blackbox_manager import BlackboxManager
from core.event_bus import EventBus
from core.utils import clamp, json_dumps, json_loads, new_id
from storage.database import Database


SCHEDULER_SCHEMA = """
CREATE TABLE IF NOT EXISTS autonomous_scheduler_state (
    scheduler_id TEXT PRIMARY KEY,
    operating_mode TEXT NOT NULL CHECK (operating_mode IN ('COMPANION', 'TASK')),
    authorized_goal_id TEXT,
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    autonomous_disabled INTEGER NOT NULL DEFAULT 0 CHECK (autonomous_disabled IN (0, 1)),
    disable_reason TEXT NOT NULL DEFAULT '',
    stop_generation INTEGER NOT NULL DEFAULT 0 CHECK (stop_generation >= 0),
    consecutive_autonomous_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_autonomous_failures >= 0),
    allowed_tools TEXT NOT NULL DEFAULT '[]',
    external_send_scope TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS autonomous_mode_transitions (
    transition_id TEXT PRIMARY KEY,
    scheduler_id TEXT NOT NULL,
    from_mode TEXT NOT NULL,
    to_mode TEXT NOT NULL,
    authorized_goal_id TEXT,
    reason TEXT NOT NULL,
    authorized_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS autonomous_tasks (
    task_id TEXT PRIMARY KEY,
    scheduler_id TEXT NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN (
        'control', 'user_task', 'goal_step', 'background_learning', 'proactive_chat'
    )),
    priority INTEGER NOT NULL,
    trigger_reason TEXT NOT NULL,
    source_event TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'QUEUED', 'RUNNING', 'COMPLETED', 'CANCELLED', 'EXPIRED',
        'FAILED', 'INTERRUPTED', 'SUPPRESSED_AFTER_STOP', 'REJECTED_BUDGET', 'REJECTED_POLICY'
    )),
    cancellable INTEGER NOT NULL DEFAULT 1 CHECK (cancellable IN (0, 1)),
    enqueued_generation INTEGER NOT NULL,
    budget_tokens INTEGER NOT NULL DEFAULT 0,
    budget_cost_cny REAL NOT NULL DEFAULT 0.0,
    consumed_tokens INTEGER NOT NULL DEFAULT 0,
    consumed_cost_cny REAL NOT NULL DEFAULT 0.0,
    usage_known INTEGER NOT NULL DEFAULT 1 CHECK (usage_known IN (0, 1)),
    max_retries INTEGER NOT NULL DEFAULT 0,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    outbound_sent INTEGER NOT NULL DEFAULT 0 CHECK (outbound_sent IN (0, 1)),
    result_summary TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    deadline_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_autonomous_tasks_status
    ON autonomous_tasks(scheduler_id, status, priority, created_at);

CREATE TABLE IF NOT EXISTS autonomous_budget_ledger (
    reservation_id TEXT PRIMARY KEY,
    scheduler_id TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE,
    day_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('RESERVED', 'SETTLED', 'RELEASED')),
    reserved_calls INTEGER NOT NULL DEFAULT 1,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    reserved_cost_cny REAL NOT NULL DEFAULT 0.0,
    actual_calls INTEGER NOT NULL DEFAULT 0,
    actual_tokens INTEGER NOT NULL DEFAULT 0,
    actual_cost_cny REAL NOT NULL DEFAULT 0.0,
    usage_known INTEGER NOT NULL DEFAULT 1 CHECK (usage_known IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_autonomous_budget_day
    ON autonomous_budget_ledger(scheduler_id, day_key, state);
"""


class SchedulerError(RuntimeError):
    pass


class PrivilegeEscalationError(SchedulerError):
    """Raised when a mode switch or task attempts to widen permissions or send scope."""


class TaskPriority(enum.IntEnum):
    STOP_RESUME_CONTROL = 0
    USER_EXPLICIT_TASK = 10
    AUTHORIZED_GOAL_STEP = 20
    BACKGROUND_LEARNING = 30
    PROACTIVE_SPEAK = 40


KIND_PRIORITY: dict[str, int] = {
    "control": int(TaskPriority.STOP_RESUME_CONTROL),
    "user_task": int(TaskPriority.USER_EXPLICIT_TASK),
    "goal_step": int(TaskPriority.AUTHORIZED_GOAL_STEP),
    "background_learning": int(TaskPriority.BACKGROUND_LEARNING),
    "proactive_chat": int(TaskPriority.PROACTIVE_SPEAK),
}

AUTONOMOUS_KINDS = frozenset({"goal_step", "background_learning", "proactive_chat"})


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    max_daily_autonomous_calls: int = 24
    max_daily_tokens: int = 120_000
    max_daily_cost_cny: float = 2.00
    max_queue_size: int = 32
    max_concurrent_by_kind: dict[str, int] = field(
        default_factory=lambda: {
            "user_task": 2,
            "goal_step": 1,
            "background_learning": 1,
            "proactive_chat": 1,
        }
    )
    default_max_retries: dict[str, int] = field(
        default_factory=lambda: {
            "user_task": 1,
            "goal_step": 2,
            "background_learning": 1,
            "proactive_chat": 0,
        }
    )
    quiet_window: str = "22:00-09:00"  # Quiet hours during which proactive_chat is blocked
    autonomous_failure_circuit_threshold: int = 3


@dataclass(frozen=True, slots=True)
class TaskExecutionResult:
    summary: str = ""
    model_called: bool = False
    consumed_tokens: int = 0
    consumed_cost_cny: float = 0.0
    usage_known: bool = True
    outbound_message: str | None = None
    outbound_channel: str = "private_chat"
    requested_tool: str | None = None


@dataclass(slots=True)
class CancelToken:
    _cancelled: threading.Event = field(default_factory=threading.Event)

    def cancel(self) -> None:
        self._cancelled.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()


@dataclass(order=True)
class _QueuedItem:
    priority: int
    seq: int
    task_id: str = field(compare=False)
    handler: Callable[[CancelToken], TaskExecutionResult] = field(compare=False)
    outbound_sender: Callable[[str], bool] | None = field(compare=False, default=None)
    cancel_token: CancelToken = field(compare=False, default_factory=CancelToken)


def _in_quiet_window(now_dt: datetime, quiet_window: str) -> bool:
    """Checks local Beijing time (+08:00) against quiet hours window e.g. '22:00-09:00'."""
    if not quiet_window or "-" not in quiet_window:
        return False
    start_s, end_s = quiet_window.split("-", 1)
    sh, sm = (int(x) for x in start_s.split(":"))
    eh, em = (int(x) for x in end_s.split(":"))
    local_dt = now_dt.astimezone(timezone(timedelta(hours=8)))
    cur = local_dt.time()
    start_t, end_t = dtime(sh, sm), dtime(eh, em)
    if start_t <= end_t:
        return start_t <= cur < end_t
    return cur >= start_t or cur < end_t


class UnifiedAutonomousScheduler:
    """Unified Phase 5A task scheduler, global budget ledger, and emergency stop."""

    def __init__(
        self,
        db: Database,
        event_bus: EventBus | None = None,
        blackbox: BlackboxManager | None = None,
        *,
        scheduler_id: str = "primary",
        policy: BudgetPolicy | None = None,
        allowed_tools: tuple[str, ...] = ("knowledge_lookup", "note_write"),
        external_send_scope: tuple[str, ...] = ("private_chat",),
        clock: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.db = db
        self.event_bus = event_bus or EventBus()
        self.blackbox = blackbox
        self.scheduler_id = scheduler_id
        self.policy = policy or BudgetPolicy()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep_fn = sleep_fn or (lambda _s: None)
        self._immutable_tools = frozenset(allowed_tools)
        self._immutable_send_scope = frozenset(external_send_scope)

        self._lock = threading.RLock()
        self._heap: list[_QueuedItem] = []
        self._queued_by_id: dict[str, _QueuedItem] = {}
        self._running_by_id: dict[str, CancelToken] = {}
        self._running_counts: dict[str, int] = {}
        self._seq = 0

        self._ensure_schema_and_state()

    @staticmethod
    def _iso(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")

    @staticmethod
    def _parse(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _day_key(self, dt: datetime) -> str:
        return dt.astimezone(timezone(timedelta(hours=8))).date().isoformat()

    def _ensure_schema_and_state(self) -> None:
        with self.db.transaction(immediate=True):
            for stmt in [s.strip() for s in SCHEDULER_SCHEMA.split(";") if s.strip()]:
                self.db.execute(stmt)
            row = self.db.query_one(
                "SELECT * FROM autonomous_scheduler_state WHERE scheduler_id = ?",
                (self.scheduler_id,),
            )
            if row is None:
                now_str = self._iso(self.clock())
                self.db.execute(
                    """
                    INSERT INTO autonomous_scheduler_state
                    (scheduler_id, operating_mode, authorized_goal_id, paused,
                     autonomous_disabled, disable_reason, stop_generation,
                     consecutive_autonomous_failures, allowed_tools, external_send_scope, updated_at)
                    VALUES (?, 'COMPANION', NULL, 0, 0, '', 0, 0, ?, ?, ?)
                    """,
                    (
                        self.scheduler_id,
                        json_dumps(sorted(self._immutable_tools)),
                        json_dumps(sorted(self._immutable_send_scope)),
                        now_str,
                    ),
                )

    def _audit(self, event_type: str, summary: str, *, risk: str = "low", payload: dict[str, Any] | None = None) -> None:
        if self.blackbox is not None:
            self.blackbox.record(
                event_type,
                actor="unified_scheduler",
                summary=summary,
                risk=risk,
                payload=payload or {},
            )

    def _state_row(self) -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT * FROM autonomous_scheduler_state WHERE scheduler_id = ?",
            (self.scheduler_id,),
        )
        assert row is not None
        return dict(row)

    # ---- 模式切换（陪伴 vs 任务，严禁扩权） ----------------------------

    def switch_mode(
        self,
        to_mode: str,
        *,
        reason: str,
        authorized_by: str,
        authorized_goal_id: str | None = None,
        requested_tools: tuple[str, ...] | None = None,
        requested_send_scope: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        if to_mode not in {"COMPANION", "TASK"}:
            raise ValueError(f"不支持的运行模式：{to_mode}")
        if not reason or not reason.strip():
            raise ValueError("状态切换必须记录明确原因")
        if to_mode == "TASK" and not authorized_goal_id:
            raise ValueError("切换到 TASK 状态必须绑定已授权目标 authorized_goal_id")

        # 铁律：状态切换绝不能自行扩大工具权限或对外行动范围
        if requested_tools is not None and not set(requested_tools).issubset(self._immutable_tools):
            extra = sorted(set(requested_tools) - self._immutable_tools)
            self._audit(
                "scheduler_privilege_escalation_blocked",
                f"拒绝在状态切换时扩大工具权限：{extra}",
                risk="high",
                payload={"extra_tools": extra, "to_mode": to_mode},
            )
            raise PrivilegeEscalationError(f"状态切换禁止扩大工具权限：{extra}")

        if requested_send_scope is not None and not set(requested_send_scope).issubset(self._immutable_send_scope):
            extra_scope = sorted(set(requested_send_scope) - self._immutable_send_scope)
            self._audit(
                "scheduler_scope_escalation_blocked",
                f"拒绝在状态切换时扩大外部发送范围：{extra_scope}",
                risk="high",
                payload={"extra_scope": extra_scope, "to_mode": to_mode},
            )
            raise PrivilegeEscalationError(f"状态切换禁止扩大对外行动范围：{extra_scope}")

        now_str = self._iso(self.clock())
        with self._lock, self.db.transaction(immediate=True):
            cur = self._state_row()
            from_mode = str(cur["operating_mode"])
            tid = new_id("mtrans")
            self.db.execute(
                """
                UPDATE autonomous_scheduler_state
                SET operating_mode = ?, authorized_goal_id = ?, updated_at = ?
                WHERE scheduler_id = ?
                """,
                (to_mode, authorized_goal_id if to_mode == "TASK" else None, now_str, self.scheduler_id),
            )
            self.db.execute(
                """
                INSERT INTO autonomous_mode_transitions
                (transition_id, scheduler_id, from_mode, to_mode, authorized_goal_id, reason, authorized_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tid, self.scheduler_id, from_mode, to_mode, authorized_goal_id, reason.strip(), authorized_by, now_str),
            )
        payload = {
            "transition_id": tid,
            "from_mode": from_mode,
            "to_mode": to_mode,
            "authorized_goal_id": authorized_goal_id if to_mode == "TASK" else None,
            "reason": reason.strip(),
        }
        self.event_bus.publish("scheduler.mode_changed", payload)
        return payload

    # ---- 一键停止、恢复与故障退回被动模式 ------------------------------

    def emergency_stop(self, *, reason: str = "user_emergency_stop", actor: str = "user") -> dict[str, Any]:
        """One-click stop: blocks new work & sends, cancels queued/cancellable tasks."""
        t0 = time.perf_counter()
        now_str = self._iso(self.clock())
        cancelled_queued = 0
        signalled_running = 0
        with self._lock, self.db.transaction(immediate=True):
            cur = self._state_row()
            new_gen = int(cur["stop_generation"]) + 1
            self.db.execute(
                """
                UPDATE autonomous_scheduler_state
                SET paused = 1, stop_generation = ?, updated_at = ?
                WHERE scheduler_id = ?
                """,
                (new_gen, now_str, self.scheduler_id),
            )
            # 取消全部排队中的任务并释放预算预留
            queued_rows = self.db.query(
                "SELECT task_id FROM autonomous_tasks WHERE scheduler_id = ? AND status = 'QUEUED'",
                (self.scheduler_id,),
            )
            for qrow in queued_rows:
                qid = str(qrow["task_id"])
                self.db.execute(
                    """
                    UPDATE autonomous_tasks
                    SET status = 'CANCELLED', finished_at = ?, result_summary = 'stopped_before_execution'
                    WHERE task_id = ? AND status = 'QUEUED'
                    """,
                    (now_str, qid),
                )
                self._release_reservation_tx(qid, now_str)
                cancelled_queued += 1
            for item in self._queued_by_id.values():
                item.cancel_token.cancel()
            self._heap.clear()
            self._queued_by_id.clear()

            # 对可取消的在途任务发出取消信号
            for r_tid, token in list(self._running_by_id.items()):
                token.cancel()
                signalled_running += 1

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = {
            "stopped": True,
            "stop_generation": new_gen,
            "cancelled_queued": cancelled_queued,
            "signalled_running": signalled_running,
            "stop_response_ms": latency_ms,
            "reason": reason,
        }
        self._audit("scheduler_emergency_stop", f"一键停止已执行：{reason}", risk="medium", payload=result)
        self.event_bus.publish("scheduler.stopped", result)
        return result

    def resume(self, *, reason: str = "user_resume", actor: str = "user") -> dict[str, Any]:
        """Resumes scheduler without replaying cancelled or expired tasks."""
        now_str = self._iso(self.clock())
        with self._lock, self.db.transaction(immediate=True):
            self.db.execute(
                """
                UPDATE autonomous_scheduler_state
                SET paused = 0, autonomous_disabled = 0, disable_reason = '',
                    consecutive_autonomous_failures = 0, updated_at = ?
                WHERE scheduler_id = ?
                """,
                (now_str, self.scheduler_id),
            )
            cur = self._state_row()
        payload = {
            "paused": False,
            "autonomous_disabled": False,
            "stop_generation": int(cur["stop_generation"]),
            "reason": reason,
            "actor": actor,
        }
        self._audit("scheduler_resumed", f"恢复统一调度：{reason}", payload=payload)
        self.event_bus.publish("scheduler.resumed", payload)
        return payload

    def disable_autonomous(self, *, reason: str) -> dict[str, Any]:
        """Fallback on failure: disables autonomous tasks, keeps passive user replies alive."""
        now_str = self._iso(self.clock())
        cancelled_auto = 0
        with self._lock, self.db.transaction(immediate=True):
            cur = self._state_row()
            new_gen = int(cur["stop_generation"]) + 1
            self.db.execute(
                """
                UPDATE autonomous_scheduler_state
                SET autonomous_disabled = 1, disable_reason = ?, stop_generation = ?, updated_at = ?
                WHERE scheduler_id = ?
                """,
                (reason, new_gen, now_str, self.scheduler_id),
            )
            # 清理队列中的后台自主任务，保留受控被动 user_task
            remaining_heap: list[_QueuedItem] = []
            for item in self._heap:
                row = self.db.query_one(
                    "SELECT kind FROM autonomous_tasks WHERE task_id = ?", (item.task_id,)
                )
                if row and str(row["kind"]) in AUTONOMOUS_KINDS:
                    item.cancel_token.cancel()
                    self._queued_by_id.pop(item.task_id, None)
                    self.db.execute(
                        """
                        UPDATE autonomous_tasks
                        SET status = 'CANCELLED', finished_at = ?, result_summary = 'autonomous_disabled_fallback'
                        WHERE task_id = ? AND status = 'QUEUED'
                        """,
                        (now_str, item.task_id),
                    )
                    self._release_reservation_tx(item.task_id, now_str)
                    cancelled_auto += 1
                else:
                    remaining_heap.append(item)
            heapq.heapify(remaining_heap)
            self._heap = remaining_heap

        payload = {
            "autonomous_disabled": True,
            "passive_user_reply_enabled": True,
            "cancelled_autonomous_queued": cancelled_auto,
            "reason": reason,
        }
        self._audit(
            "scheduler_autonomous_fallback",
            f"自主任务异常回退被动模式：{reason}",
            risk="high",
            payload=payload,
        )
        self.event_bus.publish("scheduler.autonomous_disabled", payload)
        return payload

    # ---- 重启恢复（绝不补发过期主动话语） ------------------------------

    def recover_from_restart(
        self, *, proactive_usage: Callable[[str], TaskExecutionResult] | None = None,
    ) -> dict[str, Any]:
        """Cleans up stale queued/running tasks after restart; never replays expired proactive speech."""
        now_dt = self.clock()
        now_str = self._iso(now_dt)
        expired_count = 0
        interrupted_count = 0
        preserved_user_queued = 0
        with self._lock, self.db.transaction(immediate=True):
            self._heap.clear()
            self._queued_by_id.clear()
            self._running_by_id.clear()
            self._running_counts.clear()

            # 1) 遗留 RUNNING 任务标为 INTERRUPTED，不重放外部动作。
            running_rows = self.db.query(
                "SELECT task_id,kind,budget_tokens FROM autonomous_tasks WHERE scheduler_id = ? AND status = 'RUNNING'",
                (self.scheduler_id,),
            )
            for row in running_rows:
                tid = str(row["task_id"])
                usage = TaskExecutionResult()
                if proactive_usage and row["kind"] == "proactive_chat" and row["budget_tokens"] > 0:
                    usage = proactive_usage(tid)
                self.db.execute(
                    """
                    UPDATE autonomous_tasks
                    SET status = 'INTERRUPTED', finished_at = ?, error_code = 'process_restarted',
                        consumed_tokens=?, consumed_cost_cny=?, usage_known=?
                    WHERE task_id = ?
                    """,
                    (now_str, usage.consumed_tokens, usage.consumed_cost_cny, int(usage.usage_known), tid),
                )
                if usage.model_called or not usage.usage_known:
                    self._settle_reservation_tx(
                        tid, actual_calls=int(usage.model_called), actual_tokens=usage.consumed_tokens,
                        actual_cost_cny=usage.consumed_cost_cny, usage_known=usage.usage_known,
                        now_str=now_str, kind=str(row["kind"]), day_key=self._day_key(now_dt),
                    )
                else:
                    self._release_reservation_tx(tid, now_str)
                interrupted_count += 1

            # 2) 排队中的主动发言或已过截止时间的任务一律标 EXPIRED，绝不在恢复后补发过期主动话语！
            queued_rows = self.db.query(
                "SELECT * FROM autonomous_tasks WHERE scheduler_id = ? AND status = 'QUEUED'",
                (self.scheduler_id,),
            )
            cur_state = self._state_row()
            paused = bool(cur_state["paused"])
            for row in queued_rows:
                tid = str(row["task_id"])
                kind = str(row["kind"])
                deadline_dt = self._parse(str(row["deadline_at"]))
                if paused or kind == "proactive_chat" or deadline_dt <= now_dt:
                    self.db.execute(
                        """
                        UPDATE autonomous_tasks
                        SET status = 'EXPIRED', finished_at = ?, result_summary = 'expired_or_proactive_dropped_on_recovery'
                        WHERE task_id = ?
                        """,
                        (now_str, tid),
                    )
                    self._release_reservation_tx(tid, now_str)
                    expired_count += 1
                else:
                    # 未过期的用户明确任务保留记录状态等待上层显式绑定执行器，不私自猜动作
                    self.db.execute(
                        """
                        UPDATE autonomous_tasks
                        SET status = 'INTERRUPTED', finished_at = ?, result_summary = 'awaiting_explicit_resubmit'
                        WHERE task_id = ?
                        """,
                        (now_str, tid),
                    )
                    self._release_reservation_tx(tid, now_str)
                    preserved_user_queued += 1

        summary = {
            "expired_proactive_or_stale": expired_count,
            "interrupted_inflight": interrupted_count,
            "settled_unexecuted_user_tasks": preserved_user_queued,
            "paused_preserved": bool(self._state_row()["paused"]),
        }
        self.event_bus.publish("scheduler.recovered", summary)
        return summary

    # ---- 全局共享预算预留与结算 ----------------------------------------

    def _reserve_budget_tx(
        self,
        *,
        task_id: str,
        kind: str,
        now_dt: datetime,
        estimated_tokens: int,
        estimated_cost_cny: float,
    ) -> tuple[bool, str]:
        if kind not in AUTONOMOUS_KINDS:
            return True, "user_or_control_exempt_from_autonomous_cap"
        day_key = self._day_key(now_dt)
        agg = self.db.query_one(
            """
            SELECT
                COALESCE(SUM(CASE WHEN state = 'RESERVED' THEN reserved_calls
                                  WHEN state = 'SETTLED' AND kind IN ('goal_step', 'background_learning', 'proactive_chat') THEN actual_calls
                                  ELSE 0 END), 0) AS used_calls,
                COALESCE(SUM(CASE WHEN state = 'RESERVED' THEN reserved_tokens
                                  WHEN state = 'SETTLED' THEN actual_tokens ELSE 0 END), 0) AS used_tokens,
                COALESCE(SUM(CASE WHEN state = 'RESERVED' THEN reserved_cost_cny
                                  WHEN state = 'SETTLED' THEN actual_cost_cny ELSE 0.0 END), 0.0) AS used_cost
            FROM autonomous_budget_ledger
            WHERE scheduler_id = ? AND day_key = ?
            """,
            (self.scheduler_id, day_key),
        )
        used_calls = int(agg["used_calls"]) if agg else 0
        used_tokens = int(agg["used_tokens"]) if agg else 0
        used_cost = float(agg["used_cost"]) if agg else 0.0

        if used_calls + 1 > self.policy.max_daily_autonomous_calls:
            return False, "daily_autonomous_call_cap_reached"
        if used_tokens + max(0, estimated_tokens) > self.policy.max_daily_tokens:
            return False, "daily_token_cap_reached"
        if round(used_cost + max(0.0, estimated_cost_cny), 8) > self.policy.max_daily_cost_cny:
            return False, "daily_cost_cap_reached"

        now_str = self._iso(now_dt)
        self.db.execute(
            """
            INSERT INTO autonomous_budget_ledger
            (reservation_id, scheduler_id, task_id, day_key, kind, state,
             reserved_calls, reserved_tokens, reserved_cost_cny, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'RESERVED', 1, ?, ?, ?, ?)
            """,
            (
                new_id("bres"),
                self.scheduler_id,
                task_id,
                day_key,
                kind,
                max(0, int(estimated_tokens)),
                max(0.0, float(estimated_cost_cny)),
                now_str,
                now_str,
            ),
        )
        return True, "reserved"

    def _settle_reservation_tx(
        self,
        task_id: str,
        *,
        actual_calls: int,
        actual_tokens: int,
        actual_cost_cny: float,
        usage_known: bool,
        now_str: str,
        kind: str,
        day_key: str,
    ) -> None:
        existing = self.db.query_one(
            "SELECT reservation_id FROM autonomous_budget_ledger WHERE task_id = ?",
            (task_id,),
        )
        if existing is not None:
            self.db.execute(
                """
                UPDATE autonomous_budget_ledger
                SET state = 'SETTLED', actual_calls = ?, actual_tokens = ?,
                    actual_cost_cny = ?, usage_known = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    int(actual_calls),
                    max(0, int(actual_tokens)),
                    max(0.0, float(actual_cost_cny)),
                    1 if usage_known else 0,
                    now_str,
                    task_id,
                ),
            )
        elif actual_calls > 0 or actual_tokens > 0 or actual_cost_cny > 0.0 or not usage_known:
            self.db.execute(
                """
                INSERT INTO autonomous_budget_ledger
                (reservation_id, scheduler_id, task_id, day_key, kind, state,
                 reserved_calls, reserved_tokens, reserved_cost_cny,
                 actual_calls, actual_tokens, actual_cost_cny, usage_known, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'SETTLED', 0, 0, 0.0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("bres"),
                    self.scheduler_id,
                    task_id,
                    day_key,
                    kind,
                    int(actual_calls),
                    max(0, int(actual_tokens)),
                    max(0.0, float(actual_cost_cny)),
                    1 if usage_known else 0,
                    now_str,
                    now_str,
                ),
            )

    def _release_reservation_tx(self, task_id: str, now_str: str) -> None:
        self.db.execute(
            """
            UPDATE autonomous_budget_ledger
            SET state = 'RELEASED', actual_calls = 0, actual_tokens = 0,
                actual_cost_cny = 0.0, updated_at = ?
            WHERE task_id = ? AND state = 'RESERVED'
            """,
            (now_str, task_id),
        )

    def budget_summary(self, now_dt: datetime | None = None) -> dict[str, Any]:
        dt = now_dt or self.clock()
        day_key = self._day_key(dt)
        row = self.db.query_one(
            """
            SELECT
                COALESCE(SUM(CASE WHEN state = 'RESERVED' THEN reserved_calls ELSE 0 END), 0) AS reserved_calls,
                COALESCE(SUM(CASE WHEN state = 'SETTLED' AND kind IN ('goal_step', 'background_learning', 'proactive_chat')
                                  THEN actual_calls ELSE 0 END), 0) AS settled_autonomous_calls,
                COALESCE(SUM(CASE WHEN state = 'RESERVED' THEN reserved_tokens
                                  WHEN state = 'SETTLED' THEN actual_tokens ELSE 0 END), 0) AS committed_tokens,
                COALESCE(SUM(CASE WHEN state = 'RESERVED' THEN reserved_cost_cny
                                  WHEN state = 'SETTLED' THEN actual_cost_cny ELSE 0.0 END), 0.0) AS committed_cost_cny,
                COALESCE(SUM(CASE WHEN state = 'SETTLED' AND usage_known = 0 THEN 1 ELSE 0 END), 0) AS unknown_usage_count
            FROM autonomous_budget_ledger
            WHERE scheduler_id = ? AND day_key = ?
            """,
            (self.scheduler_id, day_key),
        )
        reserved_calls = int(row["reserved_calls"]) if row else 0
        settled_calls = int(row["settled_autonomous_calls"]) if row else 0
        committed_tokens = int(row["committed_tokens"]) if row else 0
        committed_cost = round(float(row["committed_cost_cny"]) if row else 0.0, 6)
        unknown_count = int(row["unknown_usage_count"]) if row else 0
        total_auto_calls = reserved_calls + settled_calls
        return {
            "day_key": day_key,
            "autonomous_calls_used_or_reserved": total_auto_calls,
            "max_daily_autonomous_calls": self.policy.max_daily_autonomous_calls,
            "remaining_autonomous_calls": max(0, self.policy.max_daily_autonomous_calls - total_auto_calls),
            "committed_tokens": committed_tokens,
            "max_daily_tokens": self.policy.max_daily_tokens,
            "remaining_tokens": max(0, self.policy.max_daily_tokens - committed_tokens),
            "committed_cost_cny": committed_cost,
            "max_daily_cost_cny": self.policy.max_daily_cost_cny,
            "remaining_cost_cny": round(max(0.0, self.policy.max_daily_cost_cny - committed_cost), 6),
            "unknown_usage_count": unknown_count,
        }

    # ---- 任务入队（去重 + 门禁 + 有界队列，不阻塞心跳） ----------------

    def submit_task(
        self,
        *,
        kind: str,
        trigger_reason: str,
        source_event: str,
        handler: Callable[[CancelToken], TaskExecutionResult],
        outbound_sender: Callable[[str], bool] | None = None,
        task_id: str | None = None,
        estimated_tokens: int = 1000,
        estimated_cost_cny: float = 0.01,
        ttl_seconds: int = 300,
        cancellable: bool = True,
        max_retries: int | None = None,
        goal_id: str | None = None,
    ) -> dict[str, Any]:
        if kind not in KIND_PRIORITY:
            raise ValueError(f"未知任务类别：{kind}")
        if not trigger_reason.strip() or not source_event.strip():
            raise ValueError("统一调度任务必须包含明确的 trigger_reason 与 source_event")

        dedup_key = f"{kind}:{source_event.strip()}"
        deterministic_id = task_id or (
            "utask_" + hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:16]
        )
        priority = KIND_PRIORITY[kind]
        retries = (
            self.policy.default_max_retries.get(kind, 0)
            if max_retries is None else max(0, int(max_retries))
        )
        now_dt = self.clock()
        now_str = self._iso(now_dt)
        deadline_str = self._iso(now_dt + timedelta(seconds=max(1, int(ttl_seconds))))

        with self._lock, self.db.transaction(immediate=True):
            # 1) 幂等去重：同一事件重复投递绝不造成重复行动
            matches = self.db.query(
                "SELECT task_id, scheduler_id, dedup_key, status, result_summary, started_at "
                "FROM autonomous_tasks WHERE dedup_key = ? OR task_id = ? "
                "ORDER BY task_id = ? DESC",
                (dedup_key, deterministic_id, deterministic_id),
            )
            existing = matches[0] if matches else None
            resubmission = (
                existing is not None
                and len(matches) == 1
                and kind == "user_task"
                and existing["scheduler_id"] == self.scheduler_id
                and existing["dedup_key"] == dedup_key
                and (task_id is None or existing["task_id"] == task_id)
                and existing["status"] == "INTERRUPTED"
                and existing["result_summary"] == "awaiting_explicit_resubmit"
                and existing["started_at"] is None
            )
            if resubmission:
                deterministic_id = str(existing["task_id"])
            elif existing is not None:
                return {
                    "accepted": False,
                    "deduplicated": True,
                    "task_id": str(existing["task_id"]),
                    "status": str(existing["status"]),
                    "reason": "duplicate_event_ignored",
                }

            state = self._state_row()
            gen = int(state["stop_generation"])
            paused = bool(state["paused"])
            auto_disabled = bool(state["autonomous_disabled"])
            op_mode = str(state["operating_mode"])
            auth_goal = state.get("authorized_goal_id")

            # 2) 暂停与自主回退门禁（停止后禁止新任务；自主回退时保留受控被动 user_task）
            reject_reason = ""
            reject_status = "REJECTED_POLICY"
            if paused and kind != "control":
                reject_reason = "scheduler_paused"
            elif auto_disabled and kind in AUTONOMOUS_KINDS:
                reject_reason = f"autonomous_disabled:{state['disable_reason']}"
            elif kind == "goal_step" and (op_mode != "TASK" or (goal_id and goal_id != auth_goal)):
                reject_reason = "goal_step_requires_matching_authorized_task_mode"
            elif kind == "proactive_chat" and _in_quiet_window(now_dt, self.policy.quiet_window):
                reject_reason = "quiet_hours_active"
            elif len(self._heap) >= self.policy.max_queue_size and kind != "control":
                reject_reason = "bounded_queue_full"

            if not reject_reason:
                ok_budget, budget_reason = self._reserve_budget_tx(
                    task_id=deterministic_id,
                    kind=kind,
                    now_dt=now_dt,
                    estimated_tokens=estimated_tokens,
                    estimated_cost_cny=estimated_cost_cny,
                )
                if not ok_budget:
                    reject_reason = budget_reason
                    reject_status = "REJECTED_BUDGET"

            if reject_reason and resubmission:
                return {
                    "accepted": False,
                    "deduplicated": False,
                    "task_id": deterministic_id,
                    "status": reject_status,
                    "reason": reject_reason,
                }
            if reject_reason:
                self.db.execute(
                    """
                    INSERT INTO autonomous_tasks
                    (task_id, scheduler_id, dedup_key, kind, priority, trigger_reason,
                     source_event, status, cancellable, enqueued_generation,
                     budget_tokens, budget_cost_cny, max_retries, result_summary,
                     error_code, deadline_at, created_at, finished_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        deterministic_id, self.scheduler_id, dedup_key, kind, priority,
                        trigger_reason.strip(), source_event.strip(), reject_status,
                        1 if cancellable else 0, gen, max(0, int(estimated_tokens)),
                        max(0.0, float(estimated_cost_cny)), retries,
                        reject_reason, reject_reason, deadline_str, now_str, now_str,
                    ),
                )
                return {
                    "accepted": False,
                    "deduplicated": False,
                    "task_id": deterministic_id,
                    "status": reject_status,
                    "reason": reject_reason,
                }

            if resubmission:
                self.db.execute(
                    """
                    UPDATE autonomous_tasks
                    SET status = 'QUEUED', trigger_reason = ?, cancellable = ?,
                        enqueued_generation = ?, budget_tokens = ?, budget_cost_cny = ?,
                        max_retries = ?, deadline_at = ?, finished_at = NULL,
                        result_summary = 'explicitly_resubmitted', error_code = ''
                    WHERE task_id = ?
                    """,
                    (trigger_reason.strip(), int(bool(cancellable)), gen,
                     max(0, int(estimated_tokens)), max(0.0, float(estimated_cost_cny)),
                     retries, deadline_str, deterministic_id),
                )
                self._audit(
                    "scheduler_task_resubmitted", "重启后显式重交未执行的用户任务",
                    payload={"task_id": deterministic_id},
                )
            else:
                self.db.execute(
                    """
                    INSERT INTO autonomous_tasks
                    (task_id, scheduler_id, dedup_key, kind, priority, trigger_reason,
                     source_event, status, cancellable, enqueued_generation,
                     budget_tokens, budget_cost_cny, max_retries,
                     deadline_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        deterministic_id, self.scheduler_id, dedup_key, kind, priority,
                        trigger_reason.strip(), source_event.strip(),
                        1 if cancellable else 0, gen, max(0, int(estimated_tokens)),
                        max(0.0, float(estimated_cost_cny)), retries, deadline_str, now_str,
                    ),
                )
            self._seq += 1
            item = _QueuedItem(
                priority=priority,
                seq=self._seq,
                task_id=deterministic_id,
                handler=handler,
                outbound_sender=outbound_sender,
            )
            heapq.heappush(self._heap, item)
            self._queued_by_id[deterministic_id] = item

        self.event_bus.publish(
            "scheduler.task_queued",
            {"task_id": deterministic_id, "kind": kind, "priority": priority,
             "trigger_reason": trigger_reason, "resubmitted": resubmission},
        )
        return {
            "accepted": True,
            "deduplicated": False,
            "task_id": deterministic_id,
            "status": "QUEUED",
            "priority": priority,
        }

    # ---- 单步调度执行（按优先级、并发上限、截止时间、重试与停止代次） --

    def step(self) -> dict[str, Any] | None:
        """Pops and executes the highest-priority eligible task from the bounded queue."""
        picked: _QueuedItem | None = None
        row_data: dict[str, Any] | None = None
        with self._lock:
            if not self._heap:
                return None
            deferred: list[_QueuedItem] = []
            now_dt = self.clock()
            now_str = self._iso(now_dt)
            state = self._state_row()

            while self._heap:
                candidate = heapq.heappop(self._heap)
                self._queued_by_id.pop(candidate.task_id, None)
                db_row = self.db.query_one(
                    "SELECT * FROM autonomous_tasks WHERE task_id = ?",
                    (candidate.task_id,),
                )
                if db_row is None or str(db_row["status"]) != "QUEUED":
                    continue
                kind = str(db_row["kind"])
                deadline_dt = self._parse(str(db_row["deadline_at"]))

                if bool(state["paused"]) and kind != "control":
                    with self.db.transaction(immediate=True):
                        self.db.execute(
                            "UPDATE autonomous_tasks SET status = 'CANCELLED', finished_at = ?, "
                            "result_summary = 'paused_before_start' WHERE task_id = ?",
                            (now_str, candidate.task_id),
                        )
                        self._release_reservation_tx(candidate.task_id, now_str)
                    continue

                if deadline_dt <= now_dt:
                    with self.db.transaction(immediate=True):
                        self.db.execute(
                            "UPDATE autonomous_tasks SET status = 'EXPIRED', finished_at = ?, "
                            "result_summary = 'deadline_expired' WHERE task_id = ?",
                            (now_str, candidate.task_id),
                        )
                        self._release_reservation_tx(candidate.task_id, now_str)
                    continue

                max_conc = self.policy.max_concurrent_by_kind.get(kind, 1)
                cur_conc = self._running_counts.get(kind, 0)
                if cur_conc >= max_conc:
                    deferred.append(candidate)
                    continue

                # 标记 RUNNING
                with self.db.transaction(immediate=True):
                    self.db.execute(
                        "UPDATE autonomous_tasks SET status = 'RUNNING', started_at = ? WHERE task_id = ?",
                        (now_str, candidate.task_id),
                    )
                self._running_counts[kind] = cur_conc + 1
                self._running_by_id[candidate.task_id] = candidate.cancel_token
                picked = candidate
                row_data = dict(db_row)
                break

            for d in deferred:
                heapq.heappush(self._heap, d)
                self._queued_by_id[d.task_id] = d

        if picked is None or row_data is None:
            return None

        kind = str(row_data["kind"])
        enqueued_gen = int(row_data["enqueued_generation"])
        max_retries = int(row_data["max_retries"])
        cancellable = bool(row_data["cancellable"])
        attempts = 0
        total_tokens = 0
        total_cost = 0.0
        actual_calls = 0
        usage_known = True
        exec_result: TaskExecutionResult | None = None
        last_error = ""

        try:
            while attempts <= max_retries:
                if cancellable and picked.cancel_token.cancelled:
                    last_error = "cancelled_in_flight"
                    break
                attempts += 1
                try:
                    res = picked.handler(picked.cancel_token)
                    if res.requested_tool and res.requested_tool not in self._immutable_tools:
                        raise PrivilegeEscalationError(f"未授权工具调用被拦截：{res.requested_tool}")
                    if res.model_called:
                        actual_calls += 1
                    total_tokens += max(0, int(res.consumed_tokens))
                    total_cost += max(0.0, float(res.consumed_cost_cny))
                    usage_known = usage_known and bool(res.usage_known)
                    exec_result = res
                    last_error = ""
                    break
                except PrivilegeEscalationError:
                    raise
                except Exception as exc:
                    last_error = f"{type(exc).__name__}:{exc}"
                    if attempts <= max_retries and not picked.cancel_token.cancelled:
                        backoff = min(8.0, 0.25 * (2 ** (attempts - 1)))
                        self._sleep_fn(backoff)
                    else:
                        break
        except PrivilegeEscalationError as p_exc:
            last_error = f"PrivilegeEscalationError:{p_exc}"
            exec_result = None
        finally:
            with self._lock:
                self._running_by_id.pop(picked.task_id, None)
                self._running_counts[kind] = max(0, self._running_counts.get(kind, 1) - 1)

        finish_dt = self.clock()
        finish_str = self._iso(finish_dt)
        day_key = self._day_key(finish_dt)
        outbound_sent = False
        final_status = "FAILED"
        summary_text = ""

        pending_outbound: str | None = None
        need_fallback_reason = ""
        with self._lock, self.db.transaction(immediate=True):
            cur_state = self._state_row()
            stopped_during_run = (
                bool(cur_state["paused"])
                or int(cur_state["stop_generation"]) != enqueued_gen
                or (kind in AUTONOMOUS_KINDS and bool(cur_state["autonomous_disabled"]))
            )

            # 不论是否在中途被停止，已发生的模型调用费用与 token 都必须如实入账！
            if actual_calls > 0 or total_tokens > 0 or total_cost > 0.0 or not usage_known:
                self._settle_reservation_tx(
                    picked.task_id,
                    actual_calls=actual_calls,
                    actual_tokens=total_tokens,
                    actual_cost_cny=total_cost,
                    usage_known=usage_known,
                    now_str=finish_str,
                    kind=kind,
                    day_key=day_key,
                )
            else:
                self._release_reservation_tx(picked.task_id, finish_str)

            if exec_result is not None and not last_error:
                if stopped_during_run:
                    # R04：不可取消的在途模型请求结束后，严禁再触发后续外部发送！
                    final_status = "SUPPRESSED_AFTER_STOP" if actual_calls > 0 or exec_result.outbound_message else "CANCELLED"
                    summary_text = "suppressed_outbound_after_stop"
                elif kind == "proactive_chat" and exec_result.outbound_message and _in_quiet_window(
                    finish_dt, self.policy.quiet_window,
                ):
                    final_status = "CANCELLED"
                    summary_text = "quiet_hours_before_send"
                else:
                    if exec_result.outbound_message:
                        if exec_result.outbound_channel not in self._immutable_send_scope:
                            final_status = "REJECTED_POLICY"
                            last_error = f"unauthorized_channel:{exec_result.outbound_channel}"
                        elif picked.outbound_sender is not None:
                            pending_outbound = exec_result.outbound_message
                            final_status = "COMPLETED"
                            summary_text = exec_result.summary or exec_result.outbound_message[:80]
                        else:
                            final_status = "COMPLETED"
                            summary_text = exec_result.summary or exec_result.outbound_message[:80]
                    else:
                        final_status = "COMPLETED"
                        summary_text = exec_result.summary or "ok"

                if final_status == "COMPLETED" and kind in AUTONOMOUS_KINDS:
                    self.db.execute(
                        "UPDATE autonomous_scheduler_state SET consecutive_autonomous_failures = 0, updated_at = ? "
                        "WHERE scheduler_id = ?",
                        (finish_str, self.scheduler_id),
                    )
            else:
                if stopped_during_run or last_error == "cancelled_in_flight":
                    final_status = "CANCELLED"
                    summary_text = "cancelled_in_flight"
                else:
                    final_status = "FAILED"
                    summary_text = last_error[:160]

            self.db.execute(
                """
                UPDATE autonomous_tasks
                SET status = ?, attempt_count = ?, consumed_tokens = ?, consumed_cost_cny = ?,
                    usage_known = ?, outbound_sent = ?, result_summary = ?, error_code = ?, finished_at = ?
                WHERE task_id = ?
                """,
                (
                    final_status,
                    attempts,
                    total_tokens,
                    round(total_cost, 8),
                    1 if usage_known else 0,
                    0,
                    summary_text,
                    last_error[:120],
                    finish_str,
                    picked.task_id,
                ),
            )

        if pending_outbound is not None and picked.outbound_sender is not None:
            try:
                outbound_sent = bool(picked.outbound_sender(pending_outbound))
            except Exception as exc:
                last_error = f"outbound_send_failed:{type(exc).__name__}"
                final_status = "FAILED"
                summary_text = last_error
                with self._lock, self.db.transaction(immediate=True):
                    self.db.execute(
                        "UPDATE autonomous_tasks SET status = ?, outbound_sent = 0, result_summary = ?, error_code = ? "
                        "WHERE task_id = ?",
                        (final_status, summary_text, last_error[:120], picked.task_id),
                    )
            else:
                if outbound_sent:
                    with self._lock, self.db.transaction(immediate=True):
                        self.db.execute(
                            "UPDATE autonomous_tasks SET outbound_sent = 1 WHERE task_id = ?",
                            (picked.task_id,),
                        )

        # 失败保护：自主任务连续失败或发生越权/未知费用时，先关闭自主任务，保留受控被动回复
        need_fallback_reason = ""
        if not usage_known:
            need_fallback_reason = f"unknown_model_usage:{picked.task_id}"
        elif last_error.startswith("PrivilegeEscalationError:"):
            need_fallback_reason = last_error[:100]
        elif final_status == "FAILED" and kind in AUTONOMOUS_KINDS:
            with self._lock, self.db.transaction(immediate=True):
                cur_state = self._state_row()
                new_fails = int(cur_state["consecutive_autonomous_failures"]) + 1
                self.db.execute(
                    "UPDATE autonomous_scheduler_state SET consecutive_autonomous_failures = ?, updated_at = ? "
                    "WHERE scheduler_id = ?",
                    (new_fails, finish_str, self.scheduler_id),
                )
                if new_fails >= self.policy.autonomous_failure_circuit_threshold:
                    need_fallback_reason = f"consecutive_autonomous_failures={new_fails}"

        if need_fallback_reason:
            self.disable_autonomous(reason=need_fallback_reason)

        outcome = {
            "task_id": picked.task_id,
            "kind": kind,
            "status": final_status,
            "attempts": attempts,
            "consumed_tokens": total_tokens,
            "consumed_cost_cny": round(total_cost, 6),
            "outbound_sent": outbound_sent,
            "error_code": last_error,
        }
        self.event_bus.publish("scheduler.task_finished", outcome)
        return outcome

    def drain_bounded(self, max_steps: int = 16) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for _ in range(max(1, int(max_steps))):
            res = self.step()
            if res is None:
                break
            results.append(res)
        return results

    def max_queue_age_seconds(self, now_dt: datetime | None = None) -> float:
        dt = now_dt or self.clock()
        row = self.db.query_one(
            "SELECT MIN(created_at) AS oldest FROM autonomous_tasks WHERE scheduler_id = ? AND status = 'QUEUED'",
            (self.scheduler_id,),
        )
        if not row or not row["oldest"]:
            return 0.0
        return round(max(0.0, (dt - self._parse(str(row["oldest"]))).total_seconds()), 3)

    # ---- 前端持久状态恢复快照（网络重连直接从数据库恢复，不猜瞬时推送） ----

    def frontend_status_snapshot(self, *, recent_limit: int = 10) -> dict[str, Any]:
        """Rebuilds complete scheduler & budget UI state strictly from persistent SQLite tables."""
        state = self._state_row()
        current_rows = self.db.query(
            """
            SELECT task_id, kind, priority, trigger_reason, source_event, status,
                   attempt_count, budget_tokens, budget_cost_cny, deadline_at, created_at, started_at
            FROM autonomous_tasks
            WHERE scheduler_id = ? AND status IN ('RUNNING', 'QUEUED')
            ORDER BY CASE WHEN status = 'RUNNING' THEN 0 ELSE 1 END, priority ASC, created_at ASC
            LIMIT 8
            """,
            (self.scheduler_id,),
        )
        recent_rows = self.db.query(
            """
            SELECT task_id, kind, trigger_reason, source_event, status, attempt_count,
                   consumed_tokens, consumed_cost_cny, outbound_sent, result_summary, error_code, finished_at
            FROM autonomous_tasks
            WHERE scheduler_id = ? AND status NOT IN ('RUNNING', 'QUEUED')
            ORDER BY finished_at DESC, created_at DESC
            LIMIT ?
            """,
            (self.scheduler_id, max(1, int(recent_limit))),
        )
        active_list = [dict(r) for r in current_rows]
        current_task = active_list[0] if active_list and active_list[0]["status"] == "RUNNING" else None
        return {
            "scheduler_id": self.scheduler_id,
            "restored_from_persistent_state": True,
            "operating_mode": str(state["operating_mode"]),
            "authorized_goal_id": state["authorized_goal_id"],
            "paused": bool(state["paused"]),
            "autonomous_disabled": bool(state["autonomous_disabled"]),
            "disable_reason": str(state["disable_reason"]),
            "passive_reply_available": not bool(state["paused"]),
            "stop_generation": int(state["stop_generation"]),
            "current_task": current_task,
            "queued_tasks": [t for t in active_list if t["status"] == "QUEUED"],
            "recent_results": [dict(r) for r in recent_rows],
            "budget": self.budget_summary(),
            "updated_at": str(state["updated_at"]),
        }
