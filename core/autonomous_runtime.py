"""Opt-in private proactive scheduling with usage accounting and telemetry."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING

from core.utils import new_id
from model.model_adapter import SCHEDULED_VOICE_INPUT_BYTES, SCHEDULED_VOICE_OUTPUT_TOKENS
from runtime.continuous_monitor import ContinuousRuntimeMonitor
from runtime.unified_scheduler import TaskExecutionResult, UnifiedAutonomousScheduler

VOICE_RESERVED_TOKENS = SCHEDULED_VOICE_INPUT_BYTES + SCHEDULED_VOICE_OUTPUT_TOKENS + 256


class AutonomousRuntime:
    def __init__(self, system):
        self.system = system
        self.scheduler = UnifiedAutonomousScheduler(
            system.db, system.event_bus, system.blackbox,
            allowed_tools=(), external_send_scope=("private_chat",),
        )
        self.monitor = ContinuousRuntimeMonitor(system.db, self.scheduler)

    def _usage(self, task_id: str) -> TaskExecutionResult:
        path = self.system.model.usage.path.resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(path, uri=True, timeout=1)) as db:
                rows = db.execute(
                    "SELECT outcome,total_tokens,estimated_cost,price_snapshot FROM model_attempts "
                    "WHERE request_id=? AND channel='backend' AND feature='proactive_voice'",
                    (task_id,),
                ).fetchall()
        except sqlite3.Error:
            return TaskExecutionResult(summary="voice_usage_unavailable", usage_known=False)
        tokens, cost, known = 0, Decimal(0), True
        for outcome, total, estimate, price in rows:
            tokens += total or 0
            try:
                snapshot = json.loads(price) if price else None
                charge = Decimal(estimate) if estimate is not None else None
            except (ValueError, InvalidOperation):
                snapshot, charge = None, None
            if (isinstance(snapshot, dict) and snapshot.get("currency") == "CNY"
                    and charge is not None and charge.is_finite() and charge >= 0):
                cost += charge
            else:
                known = False
            known = known and outcome == "ok" and total is not None
        return TaskExecutionResult(
            summary="scheduled_proactive", model_called=bool(rows), consumed_tokens=tokens,
            consumed_cost_cny=float(cost), usage_known=known,
        )

    def recover(self) -> None:
        self.scheduler.recover_from_restart(proactive_usage=self._usage)

    def status(self) -> dict:
        return {**self.scheduler.frontend_status_snapshot(), "enabled": True,
                "passive_reply_available": True, "policy_strategy": "RETAIN_RULE_BASELINE"}

    def stop(self, connected: bool) -> dict:
        result = self.scheduler.emergency_stop()
        self.sample(connected, stop_response_ms=result["stop_response_ms"])
        return result

    def resume(self) -> dict:
        return self.scheduler.resume()

    def sample(self, connected: bool, *, stop_response_ms: float | None = None) -> dict:
        return self.monitor.record_sample(
            scenario_phase="manual_stop" if stop_response_ms is not None else "normal",
            connectivity_state="ONLINE" if connected else "OFFLINE", stop_response_ms=stop_response_ms,
        )

    def report(self, hours: int) -> dict:
        now = self.scheduler.clock()
        return self.monitor.build_window_report(
            window_label=f"{hours}h", since_dt=now - timedelta(hours=hours), until_dt=now,
            evaluation_mode="runtime_observation", real_runtime_verified=False, enforce_guard=False,
        )

    def propose(self, send):
        model, settings = self.system.model, self.system.settings
        tokens, cost = 0, 0.0
        if settings.proactive_voice_enabled and model.status()["model_available"] and not model.mock_mode:
            rates = model.usage._price(settings.model_provider, settings.model_name)
            if rates is None or rates["currency"] != "CNY":
                self.scheduler.disable_autonomous(reason="proactive_voice_price_unavailable")
                return None
            tokens = VOICE_RESERVED_TOKENS
            ceiling = max(Decimal(value) for key, value in rates.items() if key != "currency")
            cost = float((tokens * ceiling / 10**6).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING))
        task_id = new_id("scheduled_voice")
        result = self.scheduler.submit_task(
            kind="proactive_chat", source_event=task_id, task_id=task_id,
            trigger_reason="heartbeat_proactive_due", estimated_tokens=tokens,
            estimated_cost_cny=cost, ttl_seconds=60,
            handler=lambda cancel: self._run_voice(cancel, task_id, tokens, cost), outbound_sender=send,
        )
        return self.scheduler.step() if result["accepted"] else result

    def _run_voice(self, cancel, task_id: str, tokens: int, cost: float) -> TaskExecutionResult:
        if cancel.cancelled:
            return TaskExecutionResult(summary="cancelled_before_voice")
        message = self.system.elysia.proactive_message(usage_request_id=task_id, allow_model=tokens > 0)
        result = self._usage(task_id) if tokens else TaskExecutionResult(summary="scheduled_proactive")
        if not result.usage_known or result.consumed_tokens > tokens or result.consumed_cost_cny > cost:
            self.scheduler.disable_autonomous(reason="proactive_usage_unconfirmed_or_over_reservation")
            return result
        return replace(result, outbound_message=message)
