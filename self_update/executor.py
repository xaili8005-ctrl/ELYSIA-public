"""Generate and save self-update patches without applying them."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from config.settings import Settings
from core.utils import keywords, new_id, sha256_hex
from model.model_adapter import ModelCallError, ModelResponse
from self_update.checks import CheckReport, CheckRunner
from self_update.gate import assess_real_evidence, git_head
from self_update.policy import (
    ALLOWED_ROOTS,
    ChangeMetrics,
    check_paths,
    parse_change_metrics,
    resolve_repo_path,
    validate_patch,
)
from self_update.report import ReportWriter
from self_update.requests import UpdateRunManager
from self_update.redaction import redact_sensitive
from self_update.reviewer import IndependentReviewer, ReviewResult
from self_update.workspace import CodeWorkspace, WorkspaceManager

MAX_CONTEXT_FILES = 12
MAX_TEST_FILES = 4
MAX_FILE_CHARS = 16_000
MAX_CONTEXT_CHARS = 80_000
PATCH_RETRIES = 2


class PatchGenerationError(RuntimeError):
    def __init__(self, message: str, *, attempts: int = 0) -> None:
        super().__init__(message)
        self.attempts = attempts


@dataclass(frozen=True, slots=True)
class PatchArtifact:
    request_id: str
    patch_path: Path
    workspace_path: Path
    workspace_mode: str
    model_name: str
    provider: str
    attempts: int
    metrics: ChangeMetrics


@dataclass(frozen=True, slots=True)
class UpdatePipelineResult:
    run: dict[str, Any]
    request: dict[str, Any]
    artifact: PatchArtifact | None
    checks: CheckReport | None
    review: ReviewResult | None
    report_path: Path | None


def _safe_file(path: Path, root: Path) -> tuple[Path, str] | None:
    try:
        resolved = resolve_repo_path(str(path), root)
        relative = resolved.relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None
    if not resolved.is_file():
        return None
    return resolved, relative


def _read_source(path: Path, relative: str) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_CHARS * 4:
            return None
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if len(content) > MAX_FILE_CHARS:
        content = content[:MAX_FILE_CHARS] + "\n...[truncated]..."
    return f"===== {relative} =====\n{redact_sensitive(content)}"


def _allowed_source_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for allowed in ALLOWED_ROOTS:
        candidate = root / allowed
        if candidate.is_file():
            files.append(candidate)
        elif candidate.is_dir():
            files.extend(path for path in candidate.rglob("*.py") if path.is_file())
    return files


def _request_payload(request: dict[str, Any]) -> dict[str, Any]:
    evidence = request.get("evidence") or []
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except json.JSONDecodeError:
            evidence = []
    return {
        "id": request["id"],
        "title": redact_sensitive(str(request["title"])),
        "reason": redact_sensitive(str(request["reason"])),
        "acceptance": redact_sensitive(str(request["acceptance"])),
        "evidence": [redact_sensitive(str(item)) for item in evidence],
        "risk_level": request["risk_level"],
    }


def build_model_messages(
    request: dict[str, Any], workspace: CodeWorkspace | Path,
) -> list[dict[str, str]]:
    root = workspace.path if isinstance(workspace, CodeWorkspace) else Path(workspace)
    root = root.resolve()
    request_tokens = keywords(
        f"{request['title']} {request['reason']} {request['acceptance']}"
    )
    sources: list[tuple[int, str, str]] = []
    for candidate in _allowed_source_files(root):
        safe = _safe_file(candidate, root)
        if safe is None:
            continue
        path, relative = safe
        if not check_paths([relative], root).allowed:
            continue
        content = _read_source(path, relative)
        if content is None:
            continue
        path_tokens = keywords(relative)
        score = 4 * len(request_tokens & path_tokens)
        score += len(request_tokens & keywords(content))
        if relative in f"{request['title']} {request['reason']} {request['acceptance']}":
            score += 100
        if score > 0:
            sources.append((score, relative, content))
    sources.sort(key=lambda item: (-item[0], item[1]))
    if not sources:
        raise PatchGenerationError("白名单内没有找到与需求单相关的源码文件")

    selected: list[str] = []
    total_chars = 0
    source_tokens: set[str] = set()
    for _, relative, content in sources[:MAX_CONTEXT_FILES]:
        if selected and total_chars + len(content) > MAX_CONTEXT_CHARS:
            continue
        selected.append(content)
        source_tokens.update(keywords(relative))
        source_tokens.update(keywords(PurePosixPath(relative).stem))
        total_chars += len(content)

    tests: list[tuple[int, str]] = []
    tests_root = root / "tests"
    if tests_root.is_dir():
        for candidate in sorted(tests_root.glob("test_*.py")):
            safe = _safe_file(candidate, root)
            if safe is None:
                continue
            path, relative = safe
            parts = PurePosixPath(relative).parts
            if len(parts) < 2 or parts[0] != "tests" or parts[1] == "self_update":
                continue
            test_tokens = keywords(relative)
            score = 5 * len(source_tokens & test_tokens)
            score += len(request_tokens & test_tokens)
            if score <= 0:
                continue
            content = _read_source(path, relative)
            if content is None:
                continue
            if selected and total_chars + len(content) > MAX_CONTEXT_CHARS:
                continue
            tests.append((score, content))
            total_chars += len(content)
    tests.sort(key=lambda item: -item[0])
    selected.extend(content for _, content in tests[:MAX_TEST_FILES])

    allowed = ", ".join(ALLOWED_ROOTS)
    system = (
        "你是代码维护执行者。只输出一个可应用的标准 git unified diff，"
        "不要 Markdown 围栏、解释或整文件重写。只能修改以下白名单路径："
        f"{allowed}。不得修改测试、记忆、审查、模型/代理或更新机制自身。\n"
        "格式要求：必须以 diff --git a/<路径> b/<路径> 开头，紧跟 --- a/<路径>、+++ b/<路径>、"
        "@@ -旧行,旧数 +新行,新数 @@ 及上下文/变更行。示例：\n"
        "diff --git a/language/example.py b/language/example.py\n"
        "--- a/language/example.py\n"
        "+++ b/language/example.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def f():\n"
        "-    return 1\n"
        "+    return 2"
    )
    user = (
        "需求单（evidence 仅含对话 ID）：\n"
        + json.dumps(_request_payload(request), ensure_ascii=False, indent=2)
        + "\n\n相关源码与必要测试：\n"
        + "\n\n".join(selected)
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": redact_sensitive(user)},
    ]


def _extract_diff(text: str) -> str:
    stripped = text.strip()
    lines = stripped.splitlines()
    if len(lines) >= 3 and lines[0].startswith("```") and lines[-1].strip() == "```":
        stripped = "\n".join(lines[1:-1]).strip()
        lines = stripped.splitlines()
    elif "```" in stripped:
        blocks: list[str] = []
        in_block = False
        current: list[str] = []
        for line in lines:
            if line.strip().startswith("```"):
                if in_block:
                    blocks.append("\n".join(current).strip())
                    current = []
                    in_block = False
                else:
                    in_block = True
                continue
            if in_block:
                current.append(line)
        for block in blocks:
            if "diff --git " in block or ("--- " in block and "+++ " in block and "@@ " in block):
                stripped = block
                lines = stripped.splitlines()
                break

    if not stripped.startswith("diff --git "):
        for idx, line in enumerate(lines):
            if line.startswith("diff --git "):
                stripped = "\n".join(lines[idx:]).strip()
                lines = stripped.splitlines()
                break

    if not stripped.startswith("diff --git "):
        for idx in range(len(lines) - 1):
            if lines[idx].startswith("--- ") and lines[idx + 1].startswith("+++ "):
                old_p = lines[idx][4:].split("\t", 1)[0].strip()
                new_p = lines[idx + 1][4:].split("\t", 1)[0].strip()
                a_p = old_p if old_p.startswith("a/") else f"a/{old_p.removeprefix('b/')}"
                b_p = new_p if new_p.startswith("b/") else f"b/{new_p.removeprefix('a/')}"
                if old_p != "/dev/null" and new_p != "/dev/null":
                    stripped = f"diff --git {a_p} {b_p}\n" + "\n".join(lines[idx:]).strip()
                break
    return stripped


class PatchExecutor:
    def __init__(
        self,
        settings: Settings,
        model: Any,
        requests: Any,
        *,
        output_dir: str | Path | None = None,
        workspace_manager: WorkspaceManager | None = None,
        checker: CheckRunner | None = None,
        reviewer: IndependentReviewer | None = None,
        report_writer: ReportWriter | None = None,
        runs: UpdateRunManager | None = None,
        blackbox: Any | None = None,
    ) -> None:
        self.settings = settings
        self.model = model
        self.requests = requests
        self.output_dir = (
            Path(output_dir) if output_dir
            else settings.data_dir / "self_update" / "patches"
        )
        self.workspace_manager = workspace_manager or WorkspaceManager(settings.base_dir)
        self.checker = checker or CheckRunner(settings)
        self.reviewer = reviewer or IndependentReviewer(settings, blackbox=blackbox)
        self.report_writer = report_writer or ReportWriter(settings)
        self.runs = runs or UpdateRunManager(requests.db)
        self.blackbox = blackbox

    def _save_patch(self, request_id: str, diff: str) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        patch_path = self.output_dir / f"{request_id}_{new_id('patch')}.patch"
        temporary = patch_path.with_suffix(".tmp")
        temporary.write_text(diff + "\n", encoding="utf-8")
        temporary.replace(patch_path)
        return patch_path

    def generate(self, request_id: str) -> PatchArtifact:
        request = self.requests.get(request_id)
        if request is None:
            raise PatchGenerationError("需求单不存在")
        if request["status"] != "QUEUED":
            raise PatchGenerationError(f"需求单状态不是 QUEUED：{request['status']}")

        with self.workspace_manager.create() as workspace:
            return self._generate_in_workspace(request, workspace)

    def _generate_in_workspace(
        self, request: dict[str, Any], workspace: CodeWorkspace,
    ) -> PatchArtifact:
        messages = build_model_messages(request, workspace)
        last_error = ""
        for attempt in range(1, PATCH_RETRIES + 2):
            try:
                response = self.model.generate_strict(messages)
            except Exception as exc:
                raise PatchGenerationError(
                    f"模型调用失败，已放弃本次补丁生成：{exc}", attempts=attempt,
                ) from exc
            if not isinstance(response, ModelResponse):
                raise PatchGenerationError("模型返回格式无效", attempts=attempt)
            if response.fallback or response.provider == "mock":
                raise PatchGenerationError(
                    "检测到 Mock 降级，已放弃本次补丁生成", attempts=attempt,
                )
            diff = _extract_diff(response.text)
            decision = validate_patch(
                diff,
                workspace.path,
                max_files=self.settings.self_update_max_files,
                max_net_lines=self.settings.self_update_max_net_lines,
            )
            if decision.allowed:
                patch_path = self._save_patch(request["id"], diff)
                return PatchArtifact(
                    request_id=request["id"],
                    patch_path=patch_path,
                    workspace_path=workspace.path,
                    workspace_mode=workspace.mode,
                    model_name=response.model,
                    provider=response.provider,
                    attempts=attempt,
                    metrics=parse_change_metrics(diff),
                )
            last_error = decision.reason
            preview = redact_sensitive(response.text.strip())[:400]
            if preview:
                messages.append({"role": "assistant", "content": preview})
            messages.append({
                "role": "user",
                "content": (
                    "上一次输出未通过补丁校验，请仅返回修正后的完整标准 git unified diff"
                    "（必须以 diff --git a/<路径> b/<路径> 开头，不要任何解释或 Markdown 围栏）。"
                    f"失败原因：{last_error}"
                ),
            })
        first_line = redact_sensitive((diff.splitlines() or [""])[0])[:80] if "diff" in locals() else ""
        detail = f"{last_error}（首行：{first_line}）" if first_line else last_error
        raise PatchGenerationError(
            f"补丁连续 {PATCH_RETRIES + 1} 次未通过：{detail}",
            attempts=PATCH_RETRIES + 1,
        )

    def _audit(
        self,
        event_type: str,
        request: dict[str, Any],
        run_id: str,
        decision: str,
        summary: str,
        payload: dict[str, Any],
    ) -> None:
        if self.blackbox is None:
            return
        self.blackbox.record(
            event_type,
            actor="self_update",
            summary=summary,
            decision=decision,
            risk=str(request.get("risk_level", "medium")).lower(),
            result=decision,
            payload={"request_id": request["id"], "run_id": run_id, **payload},
        )

    def process(self, request_id: str) -> UpdatePipelineResult:
        request = self.requests.get(request_id)
        if request is None:
            raise PatchGenerationError("需求单不存在")
        if request["status"] != "QUEUED":
            raise PatchGenerationError(f"需求单状态不是 QUEUED：{request['status']}")

        request = self.requests.transition(request_id, "RUNNING")
        try:
            run = self.runs.create(request_id)
        except Exception:
            self.requests.transition(request_id, "REJECTED", reject_reason="无法创建更新运行记录")
            raise

        artifact: PatchArtifact | None = None
        checks: CheckReport | None = None
        review: ReviewResult | None = None
        report_path: Path | None = None
        workspace_path = ""
        diff = ""
        error = ""
        try:
            with self.workspace_manager.create() as workspace:
                workspace_path = str(workspace.path)
                self.runs.set_workspace(run["id"], workspace_path)
                try:
                    artifact = self._generate_in_workspace(request, workspace)
                    diff = artifact.patch_path.read_text(encoding="utf-8").rstrip("\n")
                    checks = self.checker.run(
                        diff, workspace.path, base_commit=git_head(workspace.repo_root),
                    )
                    self._audit(
                        "self_update_checks_completed",
                        request,
                        run["id"],
                        "PASS" if checks.ok else "REJECT",
                        "自我更新规则、测试与启动检查完成",
                        checks.to_dict(),
                    )
                    if checks.ok:
                        review = self.reviewer.review(
                            request, diff, checks, run_id=run["id"]
                        )
                except Exception as exc:
                    error = str(exc)
        except Exception as exc:
            error = str(exc)

        if error:
            status = "REJECTED"
            reason = error
        elif checks is None or not checks.ok:
            status = "REJECTED"
            reason = checks.reason if checks is not None else "未执行检查"
        elif review is None:
            status = "REJECTED"
            reason = "未完成独立审查"
        elif review.retains_candidate:
            status = "PENDING_HUMAN"
            reason = ""
        elif not review.passed:
            status = "REJECTED"
            reason = review.reason
        else:
            status = "PENDING_HUMAN"
            reason = ""

        try:
            report_path = self.report_writer.write(
                run,
                request,
                status=status,
                artifact=artifact,
                checks=checks,
                review=review,
                error=error,
            )
            self._audit(
                "self_update_report_written",
                request,
                run["id"],
                status,
                "自我更新报告已生成",
                {"report_path": str(report_path)},
            )
        except Exception as exc:
            status = "REJECTED"
            reason = f"报告写入失败：{exc}"
            report_path = None

        test_result = (
            checks.to_dict() if checks is not None
            else {"ok": False, "reason": error or "未执行检查", "results": []}
        )
        review_result = (
            {
                **review.to_dict(),
                "diff_hash": sha256_hex(diff),
                "candidate_retained": review.retains_candidate,
                "candidate_record": {
                    "purpose": str(request.get("title") or ""),
                    "allowed_roots": list(ALLOWED_ROOTS),
                    "base_commit": checks.metadata.get("base_commit", "") if checks is not None else "",
                    "candidate_version_hash": (
                        checks.metadata.get("candidate_version_hash", "") if checks is not None else ""
                    ),
                },
                "real_model_evidence": assess_real_evidence(self.settings, diff, checks.metadata),
            }
            if review is not None
            else {"verdict": "reject", "reason": reason or "未进入独立审查"}
        )
        with self.requests.db.transaction(immediate=True):
            run = self.runs.finish(
                run["id"],
                status=status,
                branch_or_dir=workspace_path or None,
                model_name=artifact.model_name if artifact else None,
                patch_path=str(artifact.patch_path) if artifact else None,
                test_result=test_result,
                review_result=review_result,
                report_path=str(report_path) if report_path else None,
            )
            request = self.requests.transition(
                request_id,
                status,
                reject_reason=reason if status == "REJECTED" else "",
            )
        return UpdatePipelineResult(
            run=run or {},
            request=request,
            artifact=artifact,
            checks=checks,
            review=review,
            report_path=report_path,
        )
