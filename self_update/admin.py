"""Administrative commands for reviewed self-update runs."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from core.utils import sha256_hex
from self_update.checks import CheckReport, CheckResult
from self_update.gate import assess_real_evidence, baseline_fingerprint, git_head
from self_update.locking import UpdateLock
from self_update.policy import parse_change_metrics, validate_patch
from self_update.release import ReleaseError, ReleaseManager, ReleaseResult
from self_update.report import ReportWriter
from self_update.requests import UpdateRequestManager, UpdateRunManager

_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")


class AdminManager:
    def __init__(
        self,
        settings: Any,
        requests: UpdateRequestManager,
        runs: UpdateRunManager,
        reports: ReportWriter,
        release: ReleaseManager,
        *,
        blackbox: Any | None = None,
    ) -> None:
        self.settings = settings
        self.requests = requests
        self.runs = runs
        self.reports = reports
        self.release = release
        self.blackbox = blackbox

    @property
    def lock_path(self):
        return self.settings.data_dir / "self_update" / "update.lock"

    def list(self, *, limit: int = 20) -> list[dict[str, Any]]:
        items = []
        for run in self.runs.list(limit=limit):
            request = self.requests.get(run["request_id"]) or {}
            items.append({
                "run_id": run["id"],
                "request_id": run["request_id"],
                "title": request.get("title", ""),
                "risk": request.get("risk_level", ""),
                "status": run["status"],
                "started_at": run.get("started_at"),
                "report_path": run.get("report_path"),
            })
        return items

    def show(self, run_id: str) -> str:
        if not _ID.fullmatch(run_id):
            raise ValueError("非法运行 ID")
        run = self.runs.get(run_id)
        if run is None:
            raise ValueError("更新运行不存在")
        path = self.reports.output_dir / f"{run_id}.md"
        if path.is_file():
            return path.read_text(encoding="utf-8")
        request = self.requests.get(run["request_id"]) or {}
        return json.dumps({"run": run, "request": request}, ensure_ascii=False, indent=2)

    def reject(self, run_id: str, reason: str) -> dict[str, Any]:
        if not _ID.fullmatch(run_id):
            raise ValueError("非法运行 ID")
        reason = str(reason).strip()
        if not reason:
            raise ValueError("拒绝时必须填写原因")
        with UpdateLock(self.lock_path):
            run = self.runs.get(run_id)
            if run is None:
                raise ValueError("更新运行不存在")
            request = self.requests.get(run["request_id"])
            if request is None:
                raise ValueError("需求单不存在")
            if request["status"] != "PENDING_HUMAN" or run["status"] != "PENDING_HUMAN":
                raise ValueError("只有 PENDING_HUMAN 运行可以人工拒绝")
            if self.blackbox is not None:
                event_id = self.blackbox.record(
                    "self_update_release_rejected",
                    actor="self_update_admin",
                    summary=reason,
                    decision="REJECT",
                    risk=str(request.get("risk_level", "medium")).lower(),
                    result="rejected",
                    payload={"request_id": request["id"], "run_id": run_id},
                )
                if not event_id:
                    raise ReleaseError("Blackbox 审计写入失败")
            with self.requests.db.transaction(immediate=True):
                self.requests.transition(request["id"], "REJECTED", reject_reason=reason)
                self.runs.finish(
                    run_id, status="REJECTED",
                    release_result={"status": "rejected", "reason": reason},
                )
            self.reports.append_resolution(run_id, status="REJECTED", reason=reason)
            return self.runs.get(run_id) or run

    def approve(self, run_id: str, confirmation: str) -> ReleaseResult:
        return self.release.approve(run_id, confirmation=confirmation)

    def re_review(self, run_id: str, reviewer: Any) -> dict[str, Any]:
        if not _ID.fullmatch(run_id):
            raise ValueError("非法运行 ID")
        with UpdateLock(self.lock_path):
            run = self.runs.get(run_id)
            if run is None:
                raise ValueError("更新运行不存在")
            request = self.requests.get(run["request_id"])
            if request is None:
                raise ValueError("需求单不存在")
            if request["status"] != "PENDING_HUMAN" or run["status"] != "PENDING_HUMAN":
                raise ReleaseError("只有 PENDING_HUMAN 候选可以重新执行独立审查")
            raw_checks = json.loads(run["test_result"]) if isinstance(run.get("test_result"), str) else (run.get("test_result") or {})
            if raw_checks.get("ok") is not True:
                raise ReleaseError("候选检查未通过，不能执行独立审查")
            metadata = raw_checks.get("metadata") if isinstance(raw_checks.get("metadata"), dict) else {}
            patch_path = Path(str(run.get("patch_path") or "")).resolve()
            patch_root = (self.settings.data_dir / "self_update" / "patches").resolve()
            try:
                patch_path.relative_to(patch_root)
                diff = patch_path.read_text(encoding="utf-8").rstrip("\n")
            except (OSError, ValueError) as exc:
                raise ReleaseError("补丁文件缺失或不在补丁目录") from exc
            if metadata.get("candidate_diff_hash") != sha256_hex(diff):
                raise ReleaseError("候选补丁哈希与检查记录不一致，禁止复用旧检查")
            if metadata.get("base_commit") and metadata.get("base_commit") != git_head(self.settings.base_dir):
                raise ReleaseError("受检基线版本已变化，须重新生成并检查候选")
            if metadata.get("baseline_fingerprint") and metadata.get("baseline_fingerprint") != baseline_fingerprint(self.settings.base_dir):
                raise ReleaseError("行为基线或计量边界已变化，须重新生成并检查候选")
            decision = validate_patch(
                diff,
                self.settings.base_dir,
                max_files=self.settings.self_update_max_files,
                max_net_lines=self.settings.self_update_max_net_lines,
            )
            if not decision.allowed:
                raise ReleaseError(f"补丁复核失败：{decision.reason}")
            check_results = tuple(
                CheckResult(
                    str(item.get("name") or ""),
                    bool(item.get("ok")),
                    str(item.get("reason") or ""),
                    dict(item.get("details") or {}),
                )
                for item in raw_checks.get("results", [])
                if isinstance(item, dict)
            )
            checks = CheckReport(check_results, metadata)
            review = reviewer.review(request, diff, checks, run_id=run_id)
            if review.passed or review.retains_candidate:
                next_status = "PENDING_HUMAN"
                reject_reason = ""
            else:
                next_status = "REJECTED"
                reject_reason = review.reason
            artifact = SimpleNamespace(
                provider=self.settings.model_provider,
                model_name=run.get("model_name") or self.settings.model_name,
                attempts=1,
                workspace_mode="retained-candidate",
                patch_path=patch_path,
                metrics=parse_change_metrics(diff),
            )
            report_path = self.reports.write(
                run, request, status=next_status, artifact=artifact,
                checks=checks, review=review, error=reject_reason,
            )
            review_payload = {
                **review.to_dict(),
                "diff_hash": sha256_hex(diff),
                "candidate_retained": review.retains_candidate,
                "real_model_evidence": assess_real_evidence(self.settings, diff, metadata),
            }
            with self.requests.db.transaction(immediate=True):
                if next_status == "REJECTED":
                    self.requests.transition(request["id"], "REJECTED", reject_reason=reject_reason)
                updated = self.runs.finish(
                    run_id,
                    status=next_status,
                    review_result=review_payload,
                    report_path=str(report_path),
                )
            return updated or run

    def rollback(self, run_id: str | None = None) -> ReleaseResult:
        return self.release.rollback(run_id)
