"""Markdown reports for reviewed, not-yet-applied self-update runs."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from config.settings import Settings
from core.utils import now_iso
from self_update.checks import CheckReport
from self_update.gate import MODEL_RELATED_PREFIXES
from self_update.policy import ALLOWED_ROOTS
from self_update.redaction import redact_sensitive
from self_update.reviewer import ReviewResult


def _text(value: Any) -> str:
    return str(value or "").replace("\r", "").strip()


def _items(values: tuple[str, ...] | list[str]) -> str:
    cleaned = [_text(value) for value in values if _text(value)]
    return "\n".join(f"- {value}" for value in cleaned) if cleaned else "- 无"


def _evidence(request: dict[str, Any]) -> list[str]:
    value = request.get("evidence") or []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    return [str(item) for item in value]


def _check_lines(checks: CheckReport | None) -> list[str]:
    if checks is None:
        return ["- 未执行"]
    lines = []
    for result in checks.results:
        mark = "通过" if result.ok else "失败"
        lines.append(f"- {result.name}：{mark} — {_text(result.reason)}")
    return lines


def _patch_examples(artifact: Any) -> tuple[list[str], list[str]]:
    if artifact is None or not getattr(artifact, "patch_path", None):
        return [], []
    try:
        patch_path = Path(artifact.patch_path)
        if not patch_path.is_file():
            return [], []
        lines = patch_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], []
    removed: list[str] = []
    added: list[str] = []
    for line in lines:
        if line.startswith(("--- ", "+++ ", "@@", "diff --git ")):
            continue
        if line.startswith("-") and len(removed) < 5:
            snippet = redact_sensitive(line[1:].strip())
            if snippet:
                removed.append(snippet[:160])
        elif line.startswith("+") and len(added) < 5:
            snippet = redact_sensitive(line[1:].strip())
            if snippet:
                added.append(snippet[:160])
    return removed, added


def render_report(
    run: dict[str, Any],
    request: dict[str, Any],
    *,
    status: str,
    artifact: Any = None,
    checks: CheckReport | None = None,
    review: ReviewResult | None = None,
    error: str = "",
    generated_at: str | None = None,
) -> str:
    run_id = _text(run["id"])
    metadata = checks.metadata if checks is not None and isinstance(checks.metadata, dict) else {}
    lines = [
        "# 爱莉希雅夜间自我更新报告",
        "",
        f"- 运行 ID：`{run_id}`",
        f"- 需求单 ID：`{_text(request['id'])}`",
        f"- 状态：`{status}`",
        f"- 生成时间：{generated_at or now_iso()}",
        "",
        "## 需求单摘要",
        "",
        f"- 来源：{_text(request.get('source'))}",
        f"- 风险等级：{_text(request.get('risk_level'))}",
        f"- 标题：{_text(request.get('title'))}",
        f"- 原因：{_text(request.get('reason'))}",
        f"- 验收标准：{_text(request.get('acceptance'))}",
        f"- 对话证据 ID：{', '.join(_evidence(request)) or '无'}",
        "",
        "## 改动文件与行数",
        "",
    ]
    files: list[str] = []
    if artifact is None:
        lines.append("- 未生成补丁")
    else:
        metrics = artifact.metrics
        lines.extend([
            f"- 执行模型：{artifact.provider} / {artifact.model_name}",
            f"- 生成尝试次数：{artifact.attempts}",
            f"- 副本模式：{artifact.workspace_mode}",
            f"- 补丁文件：`{artifact.patch_path}`",
            f"- 文件数：{metrics.files}",
            f"- 新增行：{metrics.added_lines}；删除行：{metrics.deleted_lines}；净变更：{metrics.net_lines}",
        ])
        if checks is not None:
            for result in checks.results:
                if result.name == "rules":
                    files = [str(item) for item in result.details.get("files", [])]
        if not files and isinstance(metadata.get("changed_files"), list):
            files = [str(item) for item in metadata["changed_files"]]
        lines.append("- 涉及文件：" + (", ".join(f"`{item}`" for item in files) or "见补丁"))
        allowed_roots = metadata.get("allowed_roots") or list(ALLOWED_ROOTS)
        lines.append("- 允许修改范围：" + ", ".join(f"`{item}`" for item in allowed_roots))
        if metadata.get("base_commit"):
            lines.append(f"- 基础版本：`{metadata['base_commit']}`")
        if metadata.get("candidate_diff_hash"):
            lines.append(f"- 候选补丁哈希：`{metadata['candidate_diff_hash']}`")
        if metadata.get("candidate_version_hash"):
            lines.append(f"- 候选版本哈希：`{metadata['candidate_version_hash']}`")
    if error:
        lines.extend(["", f"- 失败原因：{_text(error)}"])

    removed_examples, added_examples = _patch_examples(artifact)
    lines.extend([
        "",
        "## 前后行为对照",
        "",
        f"- 改动前现状：{_text(request.get('reason')) or '见需求单'}",
    ])
    if removed_examples:
        lines.extend(f"  - 原实现片段：`{item}`" for item in removed_examples)
    lines.append(f"- 改动后预期：{_text(request.get('acceptance')) or '见验收标准'}")
    if added_examples:
        lines.extend(f"  - 新实现片段：`{item}`" for item in added_examples)

    lines.extend(["", "## 规则、测试与启动检查", ""])
    lines.extend(_check_lines(checks))
    lines.extend(["", "## 独立模型审查", ""])
    if review is None:
        lines.append("- 未进入独立模型审查")
    else:
        lines.extend([
            f"- 结论：`{review.verdict}`（状态：`{review.status}`）",
            f"- 审查模型：{review.provider} / {review.model}",
            f"- 匹配需求：{review.matches_request}",
            f"- 理由：{_text(review.reason)}",
            "- 范围外改动：",
            _items(review.out_of_scope_changes),
            "- 副作用：",
            _items(review.side_effects),
            "- 关注项：",
            _items(review.concerns),
        ])

    touches_model_paths = any(
        any(path.startswith(prefix) for prefix in MODEL_RELATED_PREFIXES)
        for path in files
    )
    lines.extend(["", "## 成本与计量评估", ""])
    if artifact is None:
        lines.append("- 未生成有效候选，无运行期模型成本变化。")
    elif touches_model_paths:
        lines.append("- 触及模型/对话相关路径：发布前必须附带同版本真实评测证据，并与阶段 1 成本基线及 0E 账本核对。")
    else:
        lines.append("- 未触及模型调用策略，预期运行期无新增模型调用成本。")

    lines.extend(["", "## 风险提示", ""])
    if str(request.get("risk_level")).upper() == "HIGH":
        lines.append("- 需求单风险等级为 HIGH，必须人工逐项确认。")
    retained_without_review = bool(review is not None and review.retains_candidate)
    if status == "PENDING_HUMAN" and retained_without_review:
        lines.append("- 独立审查不可用或输出无法解析，候选已保留但补丁尚未应用，正式代码与应用数据均未改变。")
    elif status == "PENDING_HUMAN":
        lines.append("- 审查已通过，但补丁尚未应用，正式代码与应用数据均未改变。")
    else:
        lines.append("- 本次更新已拒绝，补丁不会生效。")
    lines.append("- 测试与启动检查在隔离副本执行，不代表已经完成正式版本发布。")

    lines.extend(["", "## 如何确认或拒绝", ""])
    if status == "PENDING_HUMAN" and retained_without_review:
        lines.extend([
            "当前独立审查尚未完成，不能直接发布；恢复审查模型后可重跑审查，或直接人工拒绝：",
            "",
            "```powershell",
            f"python scripts/self_update_admin.py review {run_id}",
            f"python scripts/self_update_admin.py reject {run_id} --reason \"填写拒绝原因\"",
            "```",
        ])
    elif status == "PENDING_HUMAN":
        lines.extend([
            "确认生效前请逐项核对报告；approve 会备份当前代码和数据库、应用补丁、重启后端并执行健康与首次对话检查。",
            "",
            "```powershell",
            f"python scripts/self_update_admin.py approve {run_id} --confirm {run_id}",
            f"python scripts/self_update_admin.py reject {run_id} --reason \"填写拒绝原因\"",
            "```",
            "",
            "若生效后需要恢复，可执行：",
            "",
            "```powershell",
            f"python scripts/self_update_admin.py rollback {run_id}",
            "```",
        ])
    else:
        lines.append("该运行已处于 REJECTED，不能确认生效；可在后续管理命令中查看原因。")
    return "\n".join(lines).rstrip() + "\n"


class ReportWriter:
    def __init__(self, settings: Settings, *, output_dir: str | Path | None = None) -> None:
        self.output_dir = Path(output_dir) if output_dir else (
            settings.data_dir / "self_update" / "reports"
        )

    def read(self, run_id: str) -> str | None:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", run_id):
            raise ValueError("非法运行 ID，无法读取报告")
        root = self.output_dir.resolve()
        path = root / f"{run_id}.md"
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("报告路径超出读取边界")
        try:
            return path.read_text(encoding="utf-8") if path.is_file() else None
        except FileNotFoundError:
            return None

    def write(
        self,
        run: dict[str, Any],
        request: dict[str, Any],
        *,
        status: str,
        artifact: Any = None,
        checks: CheckReport | None = None,
        review: ReviewResult | None = None,
        error: str = "",
    ) -> Path:
        run_id = str(run["id"])
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", run_id):
            raise ValueError("非法运行 ID，无法生成报告")
        content = render_report(
            run, request, status=status, artifact=artifact, checks=checks,
            review=review, error=error, generated_at=datetime.now().isoformat(
                timespec="seconds"
            ),
        )
        self.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.output_dir / f"{run_id}.md"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
        return path

    def append_resolution(
        self, run_id: str, *, status: str, reason: str = "",
        automatic: bool = False,
    ) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", run_id):
            raise ValueError("非法运行 ID，无法更新报告")
        path = self.output_dir / f"{run_id}.md"
        if not path.is_file():
            raise FileNotFoundError(path)
        section = [
            "",
            "## 自动处理与发布结果" if automatic else "## 人工处理与发布结果",
            "",
            f"- 更新时间：{now_iso()}",
            f"- 状态：`{_text(status)}`",
            f"- 说明：{_text(reason) or '无'}",
            "",
        ]
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            path.read_text(encoding="utf-8").rstrip() + "\n" + "\n".join(section),
            encoding="utf-8",
        )
        temporary.replace(path)
        return path
