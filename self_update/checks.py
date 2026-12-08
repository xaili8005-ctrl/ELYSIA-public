"""Rule, test, and startup checks for isolated self-update workspaces."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from config.settings import Settings
from core.utils import sha256_hex
from self_update.gate import (
    GATE_VERSION,
    baseline_fingerprint,
    behavior_report_path,
    candidate_version_hash,
    validate_behavior_report,
)
from self_update.policy import (
    ALLOWED_ROOTS,
    changed_files,
    parse_change_metrics,
    patch_added_lines,
    patch_for_worktree,
    validate_patch,
)
from self_update.redaction import redact_sensitive


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    ok: bool
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "reason": self.reason,
            "details": self.details,
        }


@dataclass(frozen=True, slots=True)
class CheckReport:
    results: tuple[CheckResult, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(result.ok for result in self.results)

    @property
    def reason(self) -> str:
        failed = next((result for result in self.results if not result.ok), None)
        return failed.reason if failed else "全部检查通过"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "metadata": self.metadata,
            "results": [result.to_dict() for result in self.results],
        }


_DANGER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("subprocess", re.compile(r"\bsubprocess\b")),
    ("os.system", re.compile(r"(?:\bos\.system\s*\(|\bfrom\s+os\s+import\s+[^\n]*\bsystem\b)")),
    ("eval", re.compile(r"\beval\s*\(")),
    ("exec", re.compile(r"\bexec\s*\(")),
    (
        "pickle 反序列化",
        re.compile(r"\b(?:pickle|dill)\b"),
    ),
    (
        "网络请求",
        re.compile(
            r"\b(?:requests|httpx|aiohttp|urllib|http|socket|ftplib|urlopen)\b"
        ),
    ),
    (
        "文件删除",
        re.compile(
            r"(?:\b(?:os\.(?:remove|unlink)|shutil\.rmtree)\s*\(|"
            r"\bfrom\s+os\s+import\s+[^\n]*\b(?:remove|unlink)\b|"
            r"\.unlink\s*\(|\brm\s+-rf\b|\bRemove-Item\b)"
        ),
    ),
    (
        "读取环境或密钥",
        re.compile(r"(?:\.env\b|\.keys\b|\bload_dotenv\b|\bdotenv_values\b)"),
    ),
    (
        "权限或审计调用",
        re.compile(
            r"\b(?:chmod|chown|set_permissions|permissions?|permission_manager|blackbox|guardian|audit)\b",
            re.IGNORECASE,
        ),
    ),
)
_EXTERNAL_DOMAIN = re.compile(r"\bhttps?://[^\s\"'<>]+", re.IGNORECASE)


def _added_lines(diff: str) -> list[tuple[str, str]]:
    return patch_added_lines(diff)


def _deletes_file(diff: str) -> bool:
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if not in_hunk and (
            line.startswith("deleted file mode ") or line.startswith("+++ /dev/null")
        ):
            return True
        if line.startswith("@@"):
            in_hunk = True
    return False


def check_rules(diff: str, workspace: Path, settings: Settings) -> CheckResult:
    decision = validate_patch(
        diff,
        workspace,
        max_files=settings.self_update_max_files,
        max_net_lines=settings.self_update_max_net_lines,
    )
    if not decision.allowed:
        return CheckResult("rules", False, decision.reason)
    if _deletes_file(diff):
        return CheckResult("rules", False, "补丁不得删除文件")
    if redact_sensitive(diff) != diff:
        return CheckResult("rules", False, "补丁包含个人信息或密钥内容")

    findings: list[dict[str, str]] = []
    for path, line in _added_lines(diff):
        for name, pattern in _DANGER_PATTERNS:
            if pattern.search(line):
                findings.append({"rule": name, "path": path, "line": line[:200]})
        if _EXTERNAL_DOMAIN.search(line):
            findings.append({"rule": "外部域名", "path": path, "line": line[:200]})
    if findings:
        names = ", ".join(sorted({item["rule"] for item in findings}))
        return CheckResult(
            "rules",
            False,
            f"补丁新增危险内容：{names}",
            {"findings": findings},
        )

    metrics = parse_change_metrics(diff)
    return CheckResult(
        "rules",
        True,
        "规则检查通过",
        {
            "files": changed_files(diff),
            "added_lines": metrics.added_lines,
            "deleted_lines": metrics.deleted_lines,
            "net_lines": metrics.net_lines,
        },
    )


def _run_process(
    command: list[str], cwd: Path, timeout: float, input_bytes: bytes | None = None,
) -> CommandResult:
    reviewer_key = os.environ.get("DH_SELF_UPDATE_REVIEWER_API_KEY_ENV", "").strip().upper()
    credential_keys = {
        "DEEPSEEK_API_KEY", "DEEPSEEK_REVIEWER_API_KEY", "EMBEDDING_API_KEY", reviewer_key,
        "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
    }
    # The isolated checks use local Git only. Keep the host's injected credential configuration out.
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("DH_", "ELYSIA_", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
        and key.upper() not in credential_keys
    }
    env["PYTHONUTF8"] = "1"
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            input=input_bytes,
            capture_output=True,
            timeout=max(1.0, timeout),
            check=False,
        )
        return CommandResult(
            completed.returncode, completed.stdout.decode("utf-8", errors="replace"),
            completed.stderr.decode("utf-8", errors="replace"),
        )
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
        return CommandResult(124, stdout, stderr, timed_out=True)
    except OSError as exc:
        return CommandResult(127, stderr=str(exc))


def _apply_patch(diff: str, workspace: Path) -> CommandResult:
    patch = patch_for_worktree(diff, workspace)
    base = ["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn"]
    checked = _run_process([*base, "--check", "-"], workspace, 30.0, patch)
    if not checked.ok:
        return checked
    return _run_process([*base, "-"], workspace, 30.0, patch)


def _failure_reason(name: str, result: CommandResult) -> str:
    if result.timed_out:
        return f"{name}超时"
    output = (result.stderr or result.stdout).strip()
    suffix = f"：{output[-800:]}" if output else ""
    return f"{name}失败（退出码 {result.returncode}）{suffix}"


_STARTUP_CHECK = r'''
import json
import sys
import tempfile
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from config.settings import Settings
from core.system_coordinator import SystemCoordinator
from server.http_api import ElysiaHTTPServer

with tempfile.TemporaryDirectory(prefix="elysia-startup-") as temporary:
    root = Path(temporary)
    settings = Settings(
        base_dir=Path.cwd(),
        data_dir=root / "data",
        logs_dir=root / "logs",
        db_path=root / "data" / "startup.db",
        key_dir=root / "data" / ".keys",
        model_api_key="",
        offline=True,
        allow_mock_fallback=True,
    )
    settings.ensure_dirs()
    system = SystemCoordinator(settings)
    server = None
    try:
        system.startup()
        server = ElysiaHTTPServer(
            system=system, host="127.0.0.1", port=0, api_token=""
        )
        server.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(
            f"http://127.0.0.1:{server._http.server_port}/health", timeout=5
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if response.status != 200 or payload.get("ok") is not True:
            raise RuntimeError("启动健康检查返回异常")
        print("startup health ok")
    finally:
        if server is not None:
            server.close()
        system.shutdown()
'''


class CheckRunner:
    def __init__(
        self,
        settings: Settings,
        *,
        command_runner: Callable[[list[str], Path, float], CommandResult] | None = None,
    ) -> None:
        self.settings = settings
        self._command_runner = command_runner or _run_process

    def run_tests(self, workspace: Path) -> CommandResult:
        if not (workspace / "tests").is_dir():
            return CommandResult(2, stderr="隔离副本缺少 tests 目录")
        return self._command_runner(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
            workspace,
            self.settings.self_update_test_timeout,
        )

    def run_startup(self, workspace: Path) -> CommandResult:
        return self._command_runner(
            [sys.executable, "-c", _STARTUP_CHECK],
            workspace,
            self.settings.self_update_startup_timeout,
        )

    def run_behavior(self, workspace: Path) -> CommandResult:
        required = (
            "scripts/evaluate_behavior_baseline.py",
            "tests/fixtures/behavior_baseline_30.jsonl",
            "tests/fixtures/behavior_baseline_30.schema.json",
            "tests/test_behavior_baseline.py",
        )
        missing = [path for path in required if not (workspace / path).is_file()]
        if missing:
            return CommandResult(2, stderr=f"隔离副本缺少行为回归文件：{missing}")
        return self._command_runner(
            [sys.executable, "scripts/evaluate_behavior_baseline.py", "--mode", "offline",
             "--output", str(behavior_report_path(workspace))],
            workspace,
            self.settings.self_update_test_timeout,
        )

    @staticmethod
    def _test_result(result: CommandResult) -> CheckResult:
        output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        if result.ok and re.search(r"\bRan 0 tests\b", output):
            return CheckResult("tests", False, "未发现可运行的测试")
        if not result.ok:
            return CheckResult("tests", False, _failure_reason("测试", result))
        return CheckResult(
            "tests",
            True,
            "全部测试通过",
            {"output": output[-1200:]},
        )

    @staticmethod
    def _startup_result(result: CommandResult) -> CheckResult:
        if not result.ok:
            return CheckResult("startup", False, _failure_reason("启动检查", result))
        return CheckResult(
            "startup",
            True,
            "隔离副本启动与健康检查通过",
            {"output": result.stdout[-1200:]},
        )

    @staticmethod
    def _behavior_result(result: CommandResult, workspace: Path) -> CheckResult:
        if not result.ok:
            return CheckResult("behavior_baseline", False, _failure_reason("离线行为回归", result))
        ok, reason, details = validate_behavior_report(behavior_report_path(workspace))
        return CheckResult("behavior_baseline", ok, reason, details)

    def run(self, diff: str, workspace: Path, *, base_commit: str | None = None) -> CheckReport:
        rule_result = check_rules(diff, workspace, self.settings)
        if not rule_result.ok:
            return CheckReport((rule_result,))

        applied = _apply_patch(diff, workspace)
        if not applied.ok:
            return CheckReport((
                rule_result,
                CheckResult("patch_apply", False, _failure_reason("补丁应用", applied)),
            ))
        metadata = {
            "gate_version": GATE_VERSION,
            "candidate_diff_hash": sha256_hex(diff.rstrip("\n")),
            "candidate_version_hash": candidate_version_hash(diff, workspace),
            "base_commit": base_commit or "",
            "baseline_fingerprint": baseline_fingerprint(workspace),
            "allowed_roots": list(ALLOWED_ROOTS),
            "changed_files": changed_files(diff),
        }
        tests = self._test_result(self.run_tests(workspace))
        if not tests.ok:
            return CheckReport((rule_result, CheckResult("patch_apply", True, "补丁已应用到隔离副本"), tests),
                               metadata)
        behavior = self._behavior_result(self.run_behavior(workspace), workspace)
        if not behavior.ok:
            return CheckReport((rule_result, CheckResult("patch_apply", True, "补丁已应用到隔离副本"),
                                tests, behavior), metadata)
        startup = self._startup_result(self.run_startup(workspace))
        return CheckReport((
            rule_result,
            CheckResult("patch_apply", True, "补丁已应用到隔离副本"),
            tests,
            behavior,
            startup,
        ), metadata)
