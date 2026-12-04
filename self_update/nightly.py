"""Nightly self-update orchestration with one lock and one queued request."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from config.settings import Settings, load_settings
from core.system_coordinator import SystemCoordinator
from core.utils import now_iso
from self_update.locking import UpdateLock, UpdateLocked
from self_update.release import BackendController
from self_update.report import ReportWriter
from self_update.requests import UpdateRequestManager, UpdateRunManager
from self_update.workspace import WorkspaceManager
from storage.database import Database


WORKER_LOCKED_EXIT_CODE = 75


@dataclass(frozen=True, slots=True)
class NightlyResult:
    status: str
    request_id: str | None = None
    detail: str = ""


def parse_nightly_time(value: str) -> tuple[int, int]:
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        raise ValueError("夜间执行时间必须为 HH:mm")
    try:
        hour, minute = (int(part) for part in parts)
    except ValueError as exc:
        raise ValueError("夜间执行时间必须为 HH:mm") from exc
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("夜间执行时间必须为 HH:mm")
    return hour, minute


def in_nightly_window(moment: datetime, scheduled: str) -> bool:
    hour, minute = parse_nightly_time(scheduled)
    return moment.hour == hour and moment.minute >= minute


def run_worker(settings: Settings, request_id: str) -> Any:
    system = SystemCoordinator(settings)
    try:
        with UpdateLock(system.self_update_release.lock_path):
            result = system.self_update_executor.process(request_id)
            if result.request["status"] == "PENDING_HUMAN":
                system.self_update_release.approve_automatic_locked(result.run["id"])
            return result
    finally:
        system.shutdown()


def mark_interrupted(settings: Settings, request_id: str, reason: str) -> None:
    system = SystemCoordinator(settings)
    try:
        with UpdateLock(system.self_update_release.lock_path):
            _mark_interrupted_locked(system, settings, request_id, reason)
    finally:
        system.shutdown()


def _mark_interrupted_locked(
    system: SystemCoordinator, settings: Settings, request_id: str, reason: str,
) -> None:
    request = system.update_requests.get(request_id)
    if request is None:
        return
    request_status = str(request["status"])
    if request_status in {"QUEUED", "RUNNING", "PENDING_HUMAN"}:
        request = system.update_requests.transition(
            request_id, "REJECTED", reject_reason=reason
        )
        request_status = "REJECTED"
    runs = system.self_update_runs.list(request_id=request_id, limit=1)
    run = runs[0] if runs else None
    cleanup_error = ""
    if run and run.get("branch_or_dir"):
        try:
            WorkspaceManager(settings.base_dir).cleanup_path(
                run["branch_or_dir"]
            )
        except Exception as exc:
            cleanup_error = f"；副本清理失败：{exc}"
    recovery_error = ""
    if run and request_status == "APPROVED":
        state = run.get("release_result") or {}
        if isinstance(state, str):
            try:
                state = json.loads(state)
            except json.JSONDecodeError:
                state = {}
        if not isinstance(state, dict):
            state = {}
        state["interrupted_at"] = now_iso()
        state["interrupted_reason"] = reason + cleanup_error
        if state.get("status") not in {"applied", "rolled_back", "rollback_failed"}:
            state["status"] = "interrupted"
        system.self_update_runs.finish(
            run["id"], status="APPROVED", release_result=state
        )
        try:
            system.self_update_release.recover_interrupted_release_locked(
                run["id"], reason + cleanup_error,
            )
        except Exception as exc:
            recovery_error = f"；中断发布恢复失败：{exc}"
        request = system.update_requests.get(request_id) or request
        request_status = str(request["status"])
        report_writer = ReportWriter(settings)
        report = report_writer.output_dir / f"{run['id']}.md"
        if request_status == "APPROVED" and report.is_file():
            try:
                report_writer.append_resolution(
                    run["id"], status="APPROVED",
                    reason=reason + cleanup_error + recovery_error,
                    automatic=True,
                )
            except Exception as exc:
                cleanup_error += f"；报告更新失败：{exc}"
    elif run and run["status"] in {"RUNNING", "PENDING_HUMAN"}:
        system.self_update_runs.finish(
            run["id"],
            status="REJECTED",
            release_result={
                "status": "interrupted", "reason": reason + cleanup_error,
            },
        )
        report_writer = ReportWriter(settings)
        report = report_writer.output_dir / f"{run['id']}.md"
        if report.is_file():
            try:
                report_writer.append_resolution(
                    run["id"], status="REJECTED", reason=reason + cleanup_error
                )
            except Exception as exc:
                cleanup_error += f"；报告更新失败：{exc}"
    elif request_status == "APPROVED":
        try:
            controller = BackendController(settings)
            if not controller.health():
                controller.start()
            controller.wait_healthy(settings.self_update_health_timeout)
        except Exception as exc:
            recovery_error = f"；中断后恢复后端失败：{exc}"
    summary = reason + cleanup_error + recovery_error
    system.blackbox.record(
        "self_update_nightly_interrupted",
        actor="self_update_nightly",
        summary=summary,
        decision="REJECT" if request_status == "REJECTED" else request_status,
        risk=str(request.get("risk_level", "medium")).lower(),
        result="rejected" if request_status == "REJECTED" else "interrupted",
        payload={"request_id": request_id, "reason": summary},
    )


class NightlyRunner:
    def __init__(
        self,
        settings: Settings,
        *,
        spawner: Callable[[str], subprocess.Popen[str]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.spawner = spawner or self._spawn_worker
        self.clock = clock or datetime.now

    @property
    def lock_path(self) -> Path:
        return self.settings.data_dir / "self_update" / "nightly.lock"

    def _spawn_worker(self, request_id: str) -> subprocess.Popen[str]:
        script = self.settings.base_dir / "scripts" / "self_update_nightly.py"
        self.settings.logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.settings.logs_dir / "self_update_nightly.log"
        log_file = log_path.open("a", encoding="utf-8")
        kwargs: dict[str, Any] = {
            "cwd": str(self.settings.base_dir),
            "stdout": log_file,
            "stderr": subprocess.STDOUT,
            "text": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        try:
            return subprocess.Popen(
                [sys.executable, str(script), "--worker", request_id], **kwargs
            )
        finally:
            log_file.close()

    @staticmethod
    def _terminate(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=15,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=15)

    def _next_request(self) -> dict[str, Any] | None:
        db = Database(self.settings.db_path)
        try:
            return UpdateRequestManager(db).next_queued()
        finally:
            db.close()

    def run(self) -> NightlyResult:
        parse_nightly_time(self.settings.self_update_nightly_time)
        if not in_nightly_window(self.clock(), self.settings.self_update_nightly_time):
            return NightlyResult("OUTSIDE_WINDOW", detail="当前不在夜间执行时段")
        with UpdateLock(self.lock_path):
            request = self._next_request()
            if request is None:
                return NightlyResult("NO_REQUEST", detail="没有 QUEUED 需求单")
            request_id = str(request["id"])
            process = self.spawner(request_id)
            try:
                returncode = process.wait(timeout=self.settings.self_update_total_timeout)
            except subprocess.TimeoutExpired:
                self._terminate(process)
                reason = (
                    "夜间更新超过总超时 "
                    f"{self.settings.self_update_total_timeout:g} 秒，已中止并拒绝"
                )
                mark_interrupted(self.settings, request_id, reason)
                return NightlyResult("TIMEOUT", request_id, reason)
            if returncode == WORKER_LOCKED_EXIT_CODE:
                return NightlyResult(
                    "BUSY", request_id, "另一个更新进程持有更新锁，需求单保留在队列中",
                )
            if returncode != 0:
                reason = f"夜间更新子进程异常退出（退出码 {returncode}）"
                mark_interrupted(self.settings, request_id, reason)
                return NightlyResult("FAILED", request_id, reason)
            return NightlyResult("COMPLETED", request_id)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    settings = load_settings()
    if len(args) == 2 and args[0] == "--worker":
        if not in_nightly_window(datetime.now(), settings.self_update_nightly_time):
            print("[self-update] OUTSIDE_WINDOW: 工作进程拒绝在夜间时段外运行")
            return 2
        try:
            run_worker(settings, args[1])
        except UpdateLocked as exc:
            print(f"[self-update] 更新锁冲突：{exc}")
            return WORKER_LOCKED_EXIT_CODE
        return 0
    if args:
        print("用法：python scripts/self_update_nightly.py")
        return 2
    try:
        result = NightlyRunner(settings).run()
    except Exception as exc:
        print(f"[self-update] 夜间任务失败：{exc}")
        return 1
    print(f"[self-update] {result.status}: {result.detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
