"""Minimum release gate for the fixed 0F behavior baseline."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
from typing import Any

from config.settings import Settings
from core.utils import sha256_hex
from self_update.policy import changed_files, resolve_repo_path

GATE_VERSION = "0G-1"
SCORING_VERSION = "0F-1"
REAL_CASE_IDS = frozenset((
    "G01", "G02", "G03", "G04", "G05", "F01", "F02", "F03",
    "I01", "I02", "I03", "I04", "M01", "M02", "M03", "M04",
))
BASELINE_FILES = (
    "tests/fixtures/behavior_baseline_30.jsonl",
    "tests/fixtures/behavior_baseline_30.schema.json",
    "tests/fixtures/behavior_baseline_0f_review.json",
    "tests/fixtures/behavior_images/transcripts.json",
    "tests/test_behavior_baseline.py",
    "scripts/evaluate_behavior_baseline.py",
    "model/usage.py",
    "scripts/model_usage_report.py",
)
BASELINE_DIRECTORIES = ("tests/fixtures/behavior_images",)
MODEL_RELATED_PREFIXES = ("language/", "interaction/", "scripts/qq_")


class EvidenceMissingError(RuntimeError):
    pass


class ReviewPendingError(RuntimeError):
    pass


def baseline_fingerprint(root: str | Path) -> str:
    root = Path(root)
    paths = set(BASELINE_FILES)
    for directory in BASELINE_DIRECTORIES:
        base = root / directory
        if base.is_dir():
            paths.update(path.relative_to(root).as_posix() for path in base.rglob("*") if path.is_file())
    digest = hashlib.sha256()
    for relative in sorted(paths):
        digest.update(relative.encode("utf-8") + b"\0")
        path = root / relative
        if path.is_file():
            digest.update(path.read_bytes())
        else:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def git_head(root: str | Path) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=Path(root), capture_output=True,
            text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def candidate_version_hash(diff: str, workspace: str | Path) -> str:
    workspace = Path(workspace)
    digest = hashlib.sha256()
    for relative in sorted(set(changed_files(diff))):
        digest.update(relative.encode("utf-8") + b"\0")
        path = resolve_repo_path(relative, workspace)
        if path.is_file():
            digest.update(path.read_bytes())
        else:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def behavior_report_path(workspace: str | Path) -> Path:
    return Path(workspace) / "logs" / "self_update_behavior_report.json"


def validate_behavior_report(path: str | Path) -> tuple[bool, str, dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        return False, "离线行为回归结果缺失", {}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"离线行为回归结果无法读取：{exc}", {}
    summary = report.get("summary") if isinstance(report, dict) else None
    if not isinstance(summary, dict):
        return False, "离线行为回归结果缺少汇总", {}
    cases = summary.get("cases")
    passed = summary.get("hard_passed")
    statuses = summary.get("statuses")
    if report.get("mode") != "offline" or cases != 30 or passed != 30 or statuses != {"passed": 30}:
        return False, "离线行为回归未完整通过 30 条", {"summary": summary}
    if summary.get("quality_verified") is not False:
        return False, "离线结果不得冒充真实模型质量验证", {"summary": summary}
    return True, "固定 30 条离线行为回归通过", {"summary": summary}


def requires_real_evidence(diff: str) -> bool:
    return any(any(path.startswith(prefix) for prefix in MODEL_RELATED_PREFIXES)
               for path in changed_files(diff))


def _all_manual_passed(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != set(REAL_CASE_IDS):
        return False
    for case in value.values():
        if not isinstance(case, dict) or not case:
            return False
        for decision in case.values():
            if not isinstance(decision, dict) or decision.get("passed") is not True:
                return False
    return True


def evidence_path(settings: Settings, diff_hash: str) -> Path:
    return settings.data_dir / "self_update" / "evidence" / f"{diff_hash}.json"


def assess_real_evidence(
    settings: Settings, diff: str, metadata: dict[str, Any],
) -> dict[str, Any]:
    if not requires_real_evidence(diff):
        return {"required": False, "ok": True, "status": "not_required", "path": None}
    diff_hash = sha256_hex(diff.rstrip("\n"))
    path = evidence_path(settings, diff_hash)
    result = {"required": True, "ok": False, "status": "missing", "path": str(path),
              "diff_hash": diff_hash}
    if not path.is_file():
        return result
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        result.update({"status": "invalid", "reason": f"证据无法读取：{exc}"})
        return result
    if not isinstance(evidence, dict):
        result.update({"status": "invalid", "reason": "证据不是 JSON 对象"})
        return result
    expected = {
        "scoring_version": SCORING_VERSION,
        "candidate_diff_hash": diff_hash,
        "base_commit": metadata.get("base_commit"),
        "candidate_version_hash": metadata.get("candidate_version_hash"),
        "baseline_fingerprint": metadata.get("baseline_fingerprint"),
    }
    for key, value in expected.items():
        if evidence.get(key) != value:
            result.update({"status": "invalid", "reason": f"证据字段不匹配：{key}"})
            return result
    summary = evidence.get("summary")
    if not isinstance(summary, dict) or summary.get("real_cases_passed") != 16 \
            or summary.get("hard_checks_passed") is not True or summary.get("quality_verified") is not True:
        result.update({"status": "invalid", "reason": "真实评测未完整通过或质量未复核"})
        return result
    if not _all_manual_passed(evidence.get("manual_review")):
        result.update({"status": "invalid", "reason": "人工复核记录缺失或未全部通过"})
        return result
    model = evidence.get("model")
    if not isinstance(model, dict) or model.get("provider") != settings.model_provider \
            or model.get("model") != settings.model_name:
        result.update({"status": "invalid", "reason": "真实评测模型配置与当前发布配置不一致"})
        return result
    result.update({"ok": True, "status": "valid", "model": model})
    return result


def write_real_evidence(
    settings: Settings, diff: str, metadata: dict[str, Any], *, model: dict[str, str],
    summary: dict[str, Any], manual_review: dict[str, Any],
) -> Path:
    diff_hash = sha256_hex(diff.rstrip("\n"))
    path = evidence_path(settings, diff_hash)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "scoring_version": SCORING_VERSION,
        "candidate_diff_hash": diff_hash,
        "base_commit": metadata.get("base_commit"),
        "candidate_version_hash": metadata.get("candidate_version_hash"),
        "baseline_fingerprint": metadata.get("baseline_fingerprint"),
        "model": model,
        "summary": summary,
        "manual_review": manual_review,
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path
