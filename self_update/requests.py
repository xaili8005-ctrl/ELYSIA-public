"""Validated self-update requests and their state transitions."""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

from core.utils import new_id, now_iso

REQUEST_SOURCES = {
    "CONVERSATION_CORRECTION": "CONVERSATION_CORRECTION",
    "TASK_FAILURE": "TASK_FAILURE",
    "SELF_REFLECTION": "SELF_REFLECTION",
    "对话纠正": "CONVERSATION_CORRECTION",
    "任务失败": "TASK_FAILURE",
    "自我复盘": "SELF_REFLECTION",
}
RISK_LEVELS = {
    "LOW": "LOW",
    "MEDIUM": "MEDIUM",
    "HIGH": "HIGH",
    "低": "LOW",
    "中": "MEDIUM",
    "高": "HIGH",
}
ALLOWED_TRANSITIONS = {
    "QUEUED": {"RUNNING", "REJECTED"},
    "RUNNING": {"PENDING_HUMAN", "REJECTED"},
    "PENDING_HUMAN": {"APPROVED", "REJECTED"},
    "APPROVED": {"APPLIED", "ROLLED_BACK"},
    "APPLIED": {"ROLLED_BACK"},
    "REJECTED": set(),
    "ROLLED_BACK": set(),
}
_EVIDENCE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _required_text(name: str, value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"需求单缺少必填字段：{name}")
    text = value.strip()
    if len(text) > limit:
        raise ValueError(f"需求单字段 {name} 超过 {limit} 字")
    return text


def _evidence_ids(value: Iterable[str] | str) -> list[str]:
    if value is None:
        raise ValueError("需求单缺少必填字段：evidence")
    values = [value] if isinstance(value, str) else list(value)
    if not values:
        raise ValueError("需求单缺少必填字段：evidence")
    evidence: list[str] = []
    for item in values:
        if not isinstance(item, str) or not _EVIDENCE_ID.fullmatch(item.strip()):
            raise ValueError("evidence 只能包含对话 ID，不能包含对话原文")
        evidence.append(item.strip())
    return evidence


class UpdateRequestManager:
    def __init__(
        self, db: Any, *, daily_max: int = 3, blackbox: Any | None = None,
    ) -> None:
        self.db = db
        self.daily_max = max(0, daily_max)
        self.blackbox = blackbox

    def _audit(
        self, event_type: str, request: dict[str, Any], decision: str,
        summary: str,
    ) -> None:
        if self.blackbox is None:
            return
        self.blackbox.record(
            event_type,
            actor="self_update",
            summary=summary,
            decision=decision,
            risk=request["risk_level"].lower(),
            payload={
                "request_id": request["id"],
                "source": request["source"],
                "status": request["status"],
                "evidence": json.loads(request["evidence"]),
            },
        )

    def create(
        self,
        *,
        source: str,
        title: str,
        reason: str,
        evidence: Iterable[str] | str,
        acceptance: str,
        risk_level: str,
    ) -> dict[str, Any]:
        normalized_source = REQUEST_SOURCES.get(str(source).strip().upper())
        if normalized_source is None:
            normalized_source = REQUEST_SOURCES.get(str(source).strip())
        if normalized_source is None:
            raise ValueError("source 必须是对话纠正、任务失败或自我复盘")
        normalized_risk = RISK_LEVELS.get(str(risk_level).strip().upper())
        if normalized_risk is None:
            normalized_risk = RISK_LEVELS.get(str(risk_level).strip())
        if normalized_risk is None:
            raise ValueError("risk_level 必须是 LOW、MEDIUM 或 HIGH")

        request_id = new_id("update_request")
        created_at = now_iso()
        request = {
            "id": request_id,
            "created_at": created_at,
            "source": normalized_source,
            "title": _required_text("title", title, 200),
            "reason": _required_text("reason", reason, 4000),
            "evidence": json.dumps(
                _evidence_ids(evidence), ensure_ascii=False, separators=(",", ":")
            ),
            "acceptance": _required_text("acceptance", acceptance, 4000),
            "risk_level": normalized_risk,
            "status": "QUEUED",
            "reject_reason": None,
        }
        with self.db.transaction(immediate=True):
            today = created_at[:10]
            row = self.db.query_one(
                "SELECT COUNT(*) AS n FROM update_requests WHERE created_at LIKE ?",
                (f"{today}%",),
            )
            if int(row["n"]) >= self.daily_max:
                raise ValueError(f"今日需求单已达上限 {self.daily_max}")
            self.db.execute(
                """
                INSERT INTO update_requests
                (id, created_at, source, title, reason, evidence, acceptance,
                 risk_level, status, reject_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request["id"], request["created_at"], request["source"],
                    request["title"], request["reason"], request["evidence"],
                    request["acceptance"], request["risk_level"],
                    request["status"], request["reject_reason"],
                ),
            )
            self._audit(
                "self_update_request_created", request, "QUEUED",
                f"自我更新需求单：{request['title']}",
            )
        return request

    def get(self, request_id: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM update_requests WHERE id = ?", (request_id,)
        )
        return dict(row) if row else None

    def list(
        self, *, status: str | None = None, limit: int = 20,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        if status is None:
            rows = self.db.query(
                "SELECT * FROM update_requests ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = self.db.query(
                "SELECT * FROM update_requests WHERE status = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            )
        return [dict(row) for row in rows]

    def next_queued(self) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM update_requests WHERE status = 'QUEUED' "
            "ORDER BY created_at ASC LIMIT 1"
        )
        return dict(row) if row else None

    def transition(
        self, request_id: str, status: str, *, reject_reason: str = "",
    ) -> dict[str, Any]:
        target = str(status).strip().upper()
        if target not in ALLOWED_TRANSITIONS:
            raise ValueError(f"未知需求单状态：{status}")
        reason = reject_reason.strip()
        if target == "REJECTED" and not reason:
            raise ValueError("拒绝需求单时必须填写 reject_reason")
        with self.db.transaction(immediate=True):
            row = self.db.query_one(
                "SELECT * FROM update_requests WHERE id = ?", (request_id,)
            )
            if row is None:
                raise ValueError("需求单不存在")
            request = dict(row)
            if request["status"] == target:
                return request
            if target not in ALLOWED_TRANSITIONS[request["status"]]:
                raise ValueError(
                    f"需求单不能从 {request['status']} 流转到 {target}"
                )
            self.db.execute(
                "UPDATE update_requests SET status = ?, reject_reason = ? WHERE id = ?",
                (target, reason if target == "REJECTED" else None, request_id),
            )
            request["status"] = target
            request["reject_reason"] = reason if target == "REJECTED" else None
            self._audit(
                "self_update_request_status_changed", request, target,
                f"需求单 {request_id} → {target}",
            )
        return request


class UpdateRunManager:
    def __init__(self, db: Any) -> None:
        self.db = db

    def create(self, request_id: str) -> dict[str, Any]:
        run_id = new_id("update_run")
        self.db.execute(
            """
            INSERT INTO update_runs
            (id, request_id, started_at, status)
            VALUES (?, ?, ?, ?)
            """,
            (run_id, request_id, now_iso(), "RUNNING"),
        )
        return self.get(run_id) or {}

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM update_runs WHERE id = ?", (run_id,)
        )
        return dict(row) if row else None

    def list(
        self, *, request_id: str | None = None, limit: int = 20,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        if request_id is None:
            rows = self.db.query(
                "SELECT * FROM update_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = self.db.query(
                "SELECT * FROM update_runs WHERE request_id = ? "
                "ORDER BY started_at DESC LIMIT ?",
                (request_id, limit),
            )
        return [dict(row) for row in rows]

    def set_workspace(self, run_id: str, branch_or_dir: str) -> None:
        self.db.execute(
            "UPDATE update_runs SET branch_or_dir = ? WHERE id = ? AND status = 'RUNNING'",
            (branch_or_dir, run_id),
        )

    def finish(
        self,
        run_id: str,
        *,
        status: str,
        branch_or_dir: str | None = None,
        model_name: str | None = None,
        patch_path: str | None = None,
        test_result: Any = None,
        review_result: Any = None,
        report_path: str | None = None,
        release_result: Any = None,
    ) -> dict[str, Any] | None:
        def encoded(value: Any) -> str | None:
            if value is None or isinstance(value, str):
                return value
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        self.db.execute(
            """
            UPDATE update_runs
            SET finished_at = ?, status = ?,
                branch_or_dir = COALESCE(?, branch_or_dir),
                model_name = COALESCE(?, model_name),
                patch_path = COALESCE(?, patch_path),
                test_result = COALESCE(?, test_result),
                review_result = COALESCE(?, review_result),
                report_path = COALESCE(?, report_path),
                release_result = COALESCE(?, release_result)
            WHERE id = ?
            """,
            (
                now_iso(), status, branch_or_dir, model_name, patch_path,
                encoded(test_result), encoded(review_result), report_path,
                encoded(release_result), run_id,
            ),
        )
        return self.get(run_id)
