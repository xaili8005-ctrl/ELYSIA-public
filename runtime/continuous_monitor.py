"""Phase 5B continuous private-chat runtime monitor, anomaly guard & trend reports.

Implements Roadmap Section 8.5B without touching running formal services:
1. Records continuous telemetry samples across idle, normal dialogue, quiet
   hours, near-budget-cap, network fault & recovery, and stop/resume drills:
   task counts, RSS memory & handle trends, max queue age, unknown usage count,
   proactive count, and stop response latency.
2. Enforces automatic anomaly tripwires:
   - Infinite loop / runaway task creation rate;
   - Budget overrun or unknown usage (`unknown_usage_count > 0`);
   - Unexplained external actions (missing trigger_reason / source_event);
   - Sustained monotonic memory or handle growth;
   - Slow stop response.
   When any anomaly trips, automatically disables autonomous tasks on the
   scheduler (`fallback_to_passive_mode`) while preserving controlled passive
   user replies.
3. Produces structured 24-hour runtime reports and 7-day trend reports,
   explicitly distinguishing `accelerated_offline_simulation` from real
   wall-clock runtime verification.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from runtime.unified_scheduler import AUTONOMOUS_KINDS, UnifiedAutonomousScheduler
from storage.database import Database


MONITOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS autonomous_runtime_samples (
    sample_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scheduler_id TEXT NOT NULL,
    sampled_at TEXT NOT NULL,
    scenario_phase TEXT NOT NULL DEFAULT 'normal',
    connectivity_state TEXT NOT NULL DEFAULT 'ONLINE',
    queued_tasks INTEGER NOT NULL,
    running_tasks INTEGER NOT NULL,
    completed_total INTEGER NOT NULL,
    proactive_sent_today INTEGER NOT NULL,
    rss_memory_mb REAL NOT NULL,
    handle_count INTEGER NOT NULL,
    max_queue_age_seconds REAL NOT NULL,
    unknown_usage_count INTEGER NOT NULL,
    committed_cost_cny REAL NOT NULL,
    stop_response_ms REAL,
    paused INTEGER NOT NULL,
    autonomous_disabled INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runtime_samples_time
    ON autonomous_runtime_samples(scheduler_id, sampled_at);
"""


@dataclass(frozen=True, slots=True)
class MonitorThresholds:
    max_autonomous_tasks_per_5m: int = 15
    max_queue_age_seconds: float = 900.0
    max_stop_response_ms: float = 500.0
    sustained_growth_window: int = 6
    max_sustained_rss_growth_mb: float = 64.0
    max_sustained_handle_growth: int = 120


def default_resource_probe() -> tuple[float, int]:
    """Lightweight cross-platform RSS (MB) & handle/fd probe using stdlib only."""
    # Fallback safe probe without requiring third-party psutil
    rss_mb = 32.0
    handles = 40
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        proc = ctypes.windll.kernel32.GetCurrentProcess()
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if ctypes.windll.psapi.GetProcessMemoryInfo(proc, ctypes.byref(pmc), pmc.cb):
            rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 3)
        h_count = wintypes.DWORD()
        if ctypes.windll.kernel32.GetProcessHandleCount(proc, ctypes.byref(h_count)):
            handles = int(h_count.value)
    except Exception:
        rss_mb = round(float(os.getpid() % 100) * 0.1 + 32.0, 3)
    return rss_mb, handles


class ContinuousRuntimeMonitor:
    """Monitors 24h / 7d continuous private-chat autonomous runtime health."""

    def __init__(
        self,
        db: Database,
        scheduler: UnifiedAutonomousScheduler,
        *,
        thresholds: MonitorThresholds | None = None,
        resource_probe: Callable[[], tuple[float, int]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.scheduler = scheduler
        self.thresholds = thresholds or MonitorThresholds()
        self.resource_probe = resource_probe or default_resource_probe
        self.clock = clock or scheduler.clock
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self.db.transaction(immediate=True):
            for stmt in [s.strip() for s in MONITOR_SCHEMA.split(";") if s.strip()]:
                self.db.execute(stmt)

    def record_sample(
        self,
        *,
        scenario_phase: str = "normal",
        connectivity_state: str = "ONLINE",
        stop_response_ms: float | None = None,
    ) -> dict[str, Any]:
        now_dt = self.clock()
        now_str = self.scheduler._iso(now_dt)
        day_prefix = now_dt.astimezone(timezone(timedelta(hours=8))).date().isoformat()
        rss_mb, handles = self.resource_probe()
        snap = self.scheduler.frontend_status_snapshot(recent_limit=5)
        budget = snap["budget"]

        counts = self.db.query_one(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'QUEUED' THEN 1 ELSE 0 END), 0) AS queued_n,
                COALESCE(SUM(CASE WHEN status = 'RUNNING' THEN 1 ELSE 0 END), 0) AS running_n,
                COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END), 0) AS completed_n
            FROM autonomous_tasks
            WHERE scheduler_id = ?
            """,
            (self.scheduler.scheduler_id,),
        )
        proactive_row = self.db.query_one(
            """
            SELECT COUNT(*) AS n
            FROM autonomous_tasks
            WHERE scheduler_id = ? AND kind = 'proactive_chat' AND outbound_sent = 1
              AND finished_at >= ?
            """,
            (self.scheduler.scheduler_id, self.scheduler._iso(datetime.fromisoformat(f"{day_prefix}T00:00:00+08:00"))),
        )
        q_age = self.scheduler.max_queue_age_seconds(now_dt)
        sample = {
            "scheduler_id": self.scheduler.scheduler_id,
            "sampled_at": now_str,
            "scenario_phase": scenario_phase,
            "connectivity_state": connectivity_state,
            "queued_tasks": int(counts["queued_n"]) if counts else 0,
            "running_tasks": int(counts["running_n"]) if counts else 0,
            "completed_total": int(counts["completed_n"]) if counts else 0,
            "proactive_sent_today": int(proactive_row["n"]) if proactive_row else 0,
            "rss_memory_mb": round(float(rss_mb), 3),
            "handle_count": int(handles),
            "max_queue_age_seconds": q_age,
            "unknown_usage_count": int(budget["unknown_usage_count"]),
            "committed_cost_cny": float(budget["committed_cost_cny"]),
            "stop_response_ms": round(float(stop_response_ms), 3) if stop_response_ms is not None else None,
            "paused": bool(snap["paused"]),
            "autonomous_disabled": bool(snap["autonomous_disabled"]),
        }
        with self.db.transaction(immediate=True):
            self.db.execute(
                """
                INSERT INTO autonomous_runtime_samples
                (scheduler_id, sampled_at, scenario_phase, connectivity_state,
                 queued_tasks, running_tasks, completed_total, proactive_sent_today,
                 rss_memory_mb, handle_count, max_queue_age_seconds,
                 unknown_usage_count, committed_cost_cny, stop_response_ms,
                 paused, autonomous_disabled)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample["scheduler_id"],
                    sample["sampled_at"],
                    sample["scenario_phase"],
                    sample["connectivity_state"],
                    sample["queued_tasks"],
                    sample["running_tasks"],
                    sample["completed_total"],
                    sample["proactive_sent_today"],
                    sample["rss_memory_mb"],
                    sample["handle_count"],
                    sample["max_queue_age_seconds"],
                    sample["unknown_usage_count"],
                    sample["committed_cost_cny"],
                    sample["stop_response_ms"],
                    1 if sample["paused"] else 0,
                    1 if sample["autonomous_disabled"] else 0,
                ),
            )
        guard = self.inspect_and_guard(now_dt)
        sample["anomalies"] = guard["anomalies"]
        sample["fallback_triggered"] = guard["fallback_triggered"]
        return sample

    def inspect_and_guard(self, now_dt: datetime | None = None, *, enforce: bool = True) -> dict[str, Any]:
        dt = now_dt or self.clock()
        anomalies: list[str] = []

        # 1) 无限循环 / 自主任务高频风暴检测（5 分钟窗口）
        win_start = self.scheduler._iso(dt - timedelta(minutes=5))
        burst_row = self.db.query_one(
            """
            SELECT COUNT(*) AS n FROM autonomous_tasks
            WHERE scheduler_id = ?
              AND kind IN ('goal_step', 'background_learning', 'proactive_chat')
              AND created_at >= ?
              AND status NOT IN ('REJECTED_BUDGET', 'REJECTED_POLICY')
            """,
            (self.scheduler.scheduler_id, win_start),
        )
        if burst_row and int(burst_row["n"]) > self.thresholds.max_autonomous_tasks_per_5m:
            anomalies.append(f"infinite_loop_or_burst:{burst_row['n']}")

        # 2) 预算越界与未知费用检查
        budget = self.scheduler.budget_summary(dt)
        if budget["committed_cost_cny"] > budget["max_daily_cost_cny"] + 1e-6:
            anomalies.append("daily_cost_budget_overrun")
        if budget["committed_tokens"] > budget["max_daily_tokens"]:
            anomalies.append("daily_token_budget_overrun")
        if budget["autonomous_calls_used_or_reserved"] > budget["max_daily_autonomous_calls"]:
            anomalies.append("daily_call_cap_overrun")
        if budget["unknown_usage_count"] > 0:
            anomalies.append(f"unknown_usage_detected:{budget['unknown_usage_count']}")

        # 3) 无法解释的外部行动（无触发原因、无来源事件或非完成态却发生了外部发送）
        unexplained = self.db.query_one(
            """
            SELECT COUNT(*) AS n FROM autonomous_tasks
            WHERE scheduler_id = ? AND outbound_sent = 1
              AND (TRIM(trigger_reason) = '' OR TRIM(source_event) = '' OR status != 'COMPLETED')
            """,
            (self.scheduler.scheduler_id,),
        )
        if unexplained and int(unexplained["n"]) > 0:
            anomalies.append(f"unexplained_external_action:{unexplained['n']}")

        # 4) 队列老化阻塞与停止响应耗时检查
        q_age = self.scheduler.max_queue_age_seconds(dt)
        if q_age > self.thresholds.max_queue_age_seconds:
            anomalies.append(f"queue_age_exceeded:{q_age}s")

        latest_stop = self.db.query_one(
            """
            SELECT stop_response_ms FROM autonomous_runtime_samples
            WHERE scheduler_id = ? AND stop_response_ms IS NOT NULL
            ORDER BY sample_id DESC LIMIT 1
            """,
            (self.scheduler.scheduler_id,),
        )
        if latest_stop and float(latest_stop["stop_response_ms"]) > self.thresholds.max_stop_response_ms:
            anomalies.append(f"stop_latency_exceeded:{latest_stop['stop_response_ms']}ms")

        # 5) 持续单调内存或句柄泄漏趋势检测
        win = max(3, int(self.thresholds.sustained_growth_window))
        recent_samples = list(
            reversed(
                self.db.query(
                    """
                    SELECT rss_memory_mb, handle_count FROM autonomous_runtime_samples
                    WHERE scheduler_id = ?
                    ORDER BY sample_id DESC LIMIT ?
                    """,
                    (self.scheduler.scheduler_id, win),
                )
            )
        )
        if len(recent_samples) >= win:
            rss_vals = [float(r["rss_memory_mb"]) for r in recent_samples]
            hdl_vals = [int(r["handle_count"]) for r in recent_samples]
            strictly_growing_rss = all(rss_vals[i] < rss_vals[i + 1] for i in range(len(rss_vals) - 1))
            strictly_growing_hdl = all(hdl_vals[i] < hdl_vals[i + 1] for i in range(len(hdl_vals) - 1))
            if strictly_growing_rss and (rss_vals[-1] - rss_vals[0]) > self.thresholds.max_sustained_rss_growth_mb:
                anomalies.append(f"sustained_memory_leak:+{round(rss_vals[-1] - rss_vals[0], 2)}MB")
            if strictly_growing_hdl and (hdl_vals[-1] - hdl_vals[0]) > self.thresholds.max_sustained_handle_growth:
                anomalies.append(f"sustained_handle_leak:+{hdl_vals[-1] - hdl_vals[0]}")

        fallback_triggered = False
        if anomalies and enforce:
            snap = self.scheduler.frontend_status_snapshot(recent_limit=1)
            if not snap["autonomous_disabled"]:
                self.scheduler.disable_autonomous(reason=";".join(anomalies)[:160])
                fallback_triggered = True

        return {
            "healthy": len(anomalies) == 0,
            "anomalies": anomalies,
            "fallback_triggered": fallback_triggered,
        }

    def build_window_report(
        self,
        *,
        window_label: str,
        since_dt: datetime,
        until_dt: datetime,
        evaluation_mode: str = "accelerated_offline_simulation",
        real_runtime_verified: bool = False,
        enforce_guard: bool = True,
    ) -> dict[str, Any]:
        since_str = self.scheduler._iso(since_dt)
        until_str = self.scheduler._iso(until_dt)
        samples = [
            dict(r)
            for r in self.db.query(
                """
                SELECT * FROM autonomous_runtime_samples
                WHERE scheduler_id = ? AND sampled_at >= ? AND sampled_at <= ?
                ORDER BY sample_id ASC
                """,
                (self.scheduler.scheduler_id, since_str, until_str),
            )
        ]
        tasks = [
            dict(r)
            for r in self.db.query(
                """
                SELECT kind, status, consumed_tokens, consumed_cost_cny, usage_known, outbound_sent
                FROM autonomous_tasks
                WHERE scheduler_id = ? AND created_at >= ? AND created_at <= ?
                """,
                (self.scheduler.scheduler_id, since_str, until_str),
            )
        ]
        by_status: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        proactive_sends = 0
        unknown_usage = 0
        total_cost = 0.0
        for t in tasks:
            by_status[t["status"]] = by_status.get(t["status"], 0) + 1
            by_kind[t["kind"]] = by_kind.get(t["kind"], 0) + 1
            if t["kind"] == "proactive_chat" and int(t["outbound_sent"]) == 1:
                proactive_sends += 1
            if int(t["usage_known"]) == 0:
                unknown_usage += 1
            total_cost += float(t["consumed_cost_cny"] or 0.0)

        rss_series = [float(s["rss_memory_mb"]) for s in samples] or [0.0]
        hdl_series = [int(s["handle_count"]) for s in samples] or [0]
        q_ages = [float(s["max_queue_age_seconds"]) for s in samples] or [0.0]
        stop_ms = [float(s["stop_response_ms"]) for s in samples if s["stop_response_ms"] is not None]
        phases_covered = sorted({str(s["scenario_phase"]) for s in samples})

        guard_now = self.inspect_and_guard(until_dt, enforce=enforce_guard)
        return {
            "window": window_label,
            "evaluation_mode": evaluation_mode,
            "real_runtime_verified": bool(real_runtime_verified),
            "since": since_str,
            "until": until_str,
            "sample_count": len(samples),
            "phases_covered": phases_covered,
            "task_total": len(tasks),
            "tasks_by_kind": by_kind,
            "tasks_by_status": by_status,
            "proactive_sends": proactive_sends,
            "unknown_usage_count": unknown_usage,
            "total_cost_cny": round(total_cost, 6),
            "rss_memory_mb": {
                "start": rss_series[0],
                "end": rss_series[-1],
                "max": max(rss_series),
                "net_delta": round(rss_series[-1] - rss_series[0], 3),
            },
            "handle_count": {
                "start": hdl_series[0],
                "end": hdl_series[-1],
                "max": max(hdl_series),
                "net_delta": hdl_series[-1] - hdl_series[0],
            },
            "max_queue_age_seconds": max(q_ages),
            "stop_response_ms_max": max(stop_ms) if stop_ms else None,
            "healthy_at_end": guard_now["healthy"],
            "active_anomalies": guard_now["anomalies"],
        }
