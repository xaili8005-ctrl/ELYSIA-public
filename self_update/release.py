"""Apply approved self-update patches with snapshots and automatic rollback."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from config.settings import Settings
from core.utils import new_id, now_iso, sha256_hex
from self_update.gate import (
    GATE_VERSION,
    EvidenceMissingError,
    ReviewPendingError,
    assess_real_evidence,
    baseline_fingerprint,
    git_head,
)
from self_update.locking import UpdateLock
from self_update.policy import (
    changed_files,
    patch_for_worktree,
    resolve_repo_path,
    validate_patch,
    validate_patch_paths,
)
from self_update.report import ReportWriter
from self_update.requests import UpdateRequestManager, UpdateRunManager
from storage.backup_manager import BackupManager

_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")
_CODE_IGNORES = {
    ".git", ".keys", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".dart_tool", "node_modules", "__pycache__", "build", "dist",
    "data", "logs",
}


class ReleaseError(RuntimeError):
    pass


class ApplicationConflictError(ReleaseError):
    pass


class RecoveryRequiredError(ReleaseError):
    pass


@dataclass(frozen=True, slots=True)
class ReleaseResult:
    applied: bool
    status: str
    run_id: str
    snapshot_id: str
    reason: str = ""


class BackendController:
    def __init__(
        self,
        settings: Settings,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        popen: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.popen = popen
        self.sleep = sleep

    @property
    def base_url(self) -> str:
        host = self.settings.http_host.strip()
        if host in {"", "0.0.0.0"}:
            host = "127.0.0.1"
        elif host == "::":
            host = "::1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.settings.http_port}"

    def _open(self, request: urllib.request.Request, timeout: float) -> Any:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=timeout)

    def health(self) -> bool:
        try:
            with self._open(
                urllib.request.Request(f"{self.base_url}/health"),
                min(5.0, self.settings.self_update_health_timeout),
            ) as response:
                return response.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def wait_healthy(
        self, timeout: float, process: subprocess.Popen[Any] | None = None,
    ) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.health():
                return
            if process is not None and process.poll() is not None:
                raise ReleaseError(f"后端进程提前退出（退出码 {process.returncode}）")
            self.sleep(0.25)
        raise ReleaseError(f"后端健康检查超时（{timeout:g} 秒）")

    def chat(self, message: str, conversation_id: str) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.settings.api_token:
            headers["X-Auth-Token"] = self.settings.api_token
        request = urllib.request.Request(
            f"{self.base_url}/chat",
            data=json.dumps({
                "message": message,
                "conversation_id": conversation_id,
            }, ensure_ascii=False).encode("utf-8"),
            headers=headers,
        )
        try:
            with self._open(request, self.settings.self_update_smoke_timeout) as response:
                payload = json.loads(response.read())
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise ReleaseError(f"发布后首次对话检查失败：{exc}") from exc
        if not isinstance(payload, dict) or not str(payload.get("reply") or "").strip():
            raise ReleaseError("发布后首次对话检查未返回有效回复")
        if payload.get("fallback"):
            raise ReleaseError("发布后首次对话检查发生 Mock 降级")
        return payload

    def _listeners(self) -> list[dict[str, Any]]:
        if os.name != "nt":
            return []
        port = int(self.settings.http_port)
        script = (
            "$c = Get-NetTCPConnection -LocalPort " + str(port) + " -State Listen -ErrorAction SilentlyContinue; "
            "if ($c) { $c | ForEach-Object { $p = Get-CimInstance Win32_Process "
            "-Filter \"ProcessId=$($_.OwningProcess)\"; [pscustomobject]@{pid=$_.OwningProcess;"
            "name=$p.Name;command_line=$p.CommandLine} } | ConvertTo-Json -Compress }"
        )
        result = self.runner(
            ["powershell.exe", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return []
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ReleaseError("无法解析实际 HTTP 端口监听进程信息") from exc
        listeners = payload if isinstance(payload, list) else [payload]
        if any(not isinstance(item, dict) for item in listeners):
            raise ReleaseError("实际 HTTP 端口监听进程信息格式无效")
        return listeners

    def stop(self) -> None:
        listeners = self._listeners()
        if not listeners and not self.health():
            return
        if self.settings.shutdown_token:
            headers = {"Content-Type": "application/json"}
            if self.settings.api_token:
                headers["X-Auth-Token"] = self.settings.api_token
            try:
                request = urllib.request.Request(
                    f"{self.base_url}/shutdown",
                    data=json.dumps({"token": self.settings.shutdown_token}).encode(),
                    headers=headers,
                )
                with self._open(request, 10):
                    pass
            except (OSError, urllib.error.URLError):
                pass
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and self.health():
            self.sleep(0.2)
        listeners = self._listeners()
        if not listeners:
            if self.health():
                raise ReleaseError("健康检查失败，但无法定位后端监听进程")
            return
        pids: set[int] = set()
        for listener in listeners:
            command_line = str(listener.get("command_line") or "")
            if not re.search(r"(?:^|\s)-m\s+server(?:\s|$)", command_line):
                raise ReleaseError("实际 HTTP 端口被非 Elysia 后端进程占用")
            pids.add(int(listener["pid"]))
        for pid in sorted(pids):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if os.name == "nt":
                if not self._listeners():
                    return
            elif not self.health():
                return
            self.sleep(0.2)
        if os.name == "nt" and self._listeners():
            raise ReleaseError("后端进程未在超时内停止")
        if self.health():
            raise ReleaseError("后端进程未在超时内停止")

    def start(self) -> int:
        if self.health():
            return -1
        self.settings.logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = self.settings.logs_dir / "backend_start.log"
        stderr_path = self.settings.logs_dir / "backend_error.log"
        stdout = stdout_path.open("ab")
        stderr = stderr_path.open("ab")
        kwargs: dict[str, Any] = {
            "cwd": str(self.settings.base_dir),
            "stdout": stdout,
            "stderr": stderr,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        try:
            process = self.popen([sys.executable, "-m", "server"], **kwargs)
        finally:
            stdout.close()
            stderr.close()
        self.wait_healthy(self.settings.self_update_restart_timeout, process)
        return process.pid


class ReleaseManager:
    def __init__(
        self,
        settings: Settings,
        db: Any,
        requests: UpdateRequestManager,
        runs: UpdateRunManager,
        *,
        backups: BackupManager,
        reports: ReportWriter,
        blackbox: Any | None = None,
        controller: BackendController | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.requests = requests
        self.runs = runs
        self.backups = backups
        self.reports = reports
        self.blackbox = blackbox
        self.controller = controller or BackendController(settings)

    @property
    def lock_path(self) -> Path:
        return self.settings.data_dir / "self_update" / "update.lock"

    @property
    def releases_dir(self) -> Path:
        return self.settings.data_dir / "self_update" / "releases"

    @property
    def transactions_dir(self) -> Path:
        return self.settings.data_dir / "self_update" / "applications"

    @property
    def diagnostics_dir(self) -> Path:
        return self.settings.data_dir / "self_update" / "diagnostics"

    @property
    def halt_path(self) -> Path:
        return self.settings.data_dir / "self_update" / "auto_apply_halted.json"

    def is_auto_apply_halted(self) -> bool:
        return self.halt_path.is_file()

    def _halt_auto_apply(
        self,
        run: dict[str, Any],
        request: dict[str, Any],
        snapshot_id: str,
        reason: str,
    ) -> Path:
        self.diagnostics_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "run_id": run["id"],
            "request_id": request["id"],
            "snapshot_id": snapshot_id,
            "reason": reason,
            "halted_at": now_iso(),
            "auto_apply_halted": True,
        }
        diagnostic_path = self.diagnostics_dir / f"{run['id']}_rollback_failed.json"
        self._write_json(diagnostic_path, payload)
        self._write_json(self.halt_path, {
            **payload,
            "diagnostic_path": str(diagnostic_path),
        })
        return diagnostic_path

    def _audit(
        self,
        event_type: str,
        request: dict[str, Any],
        run_id: str,
        decision: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        *,
        actor: str = "self_update_release",
    ) -> None:
        if self.blackbox is None:
            return
        event_id = self.blackbox.record(
            event_type,
            actor=actor,
            summary=summary,
            decision=decision,
            risk=str(request.get("risk_level", "medium")).lower(),
            result=decision.lower(),
            payload={"request_id": request["id"], "run_id": run_id, **(payload or {})},
        )
        if not event_id:
            raise ReleaseError(f"Blackbox 审计写入失败：{event_type}")

    @staticmethod
    def _encoded(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    def _load_approved_run(self, run_id: str) -> tuple[dict[str, Any], dict[str, Any], str]:
        if not _ID.fullmatch(run_id):
            raise ReleaseError("非法运行 ID")
        run = self.runs.get(run_id)
        if run is None:
            raise ReleaseError("更新运行不存在")
        request = self.requests.get(run["request_id"])
        if request is None:
            raise ReleaseError("需求单不存在")
        review = self._encoded(run.get("review_result"))
        checks = self._encoded(run.get("test_result"))
        if review.get("status") in {"unavailable", "unparseable"}:
            raise ReviewPendingError(
                f"独立审查尚未完成（{review.get('status')}）：{review.get('reason') or '待重审'}，候选保留但不能发布"
            )
        if review.get("verdict") != "pass" or review.get("matches_request") is not True:
            raise ReleaseError("独立审查未通过，不能发布")
        if checks.get("ok") is not True:
            raise ReleaseError("规则、测试或启动检查未通过，不能发布")
        report_path = str(run.get("report_path") or "")
        report_root = self.reports.output_dir.resolve()
        try:
            resolved_report = Path(report_path).resolve() if report_path else None
            if resolved_report is None:
                raise ValueError("missing report_path")
            resolved_report.relative_to(report_root)
            if not resolved_report.is_file() or resolved_report.stat().st_size <= 0:
                raise OSError("empty or missing report")
        except (OSError, ValueError) as exc:
            raise ReleaseError("早报文件缺失或不在报告目录，不能发布") from exc
        reviewed_hash = review.get("diff_hash")
        patch_path = str(run.get("patch_path") or "")
        if not patch_path:
            raise ReleaseError("运行没有可用补丁")
        patch_root = (self.settings.data_dir / "self_update" / "patches").resolve()
        try:
            resolved = Path(patch_path).resolve()
            resolved.relative_to(patch_root)
            diff = resolved.read_text(encoding="utf-8").rstrip("\n")
        except (OSError, ValueError) as exc:
            raise ReleaseError("补丁文件缺失或不在补丁目录") from exc
        decision = validate_patch(
            diff,
            self.settings.base_dir,
            max_files=self.settings.self_update_max_files,
            max_net_lines=self.settings.self_update_max_net_lines,
        )
        if not decision.allowed:
            raise ReleaseError(f"发布前补丁复核失败：{decision.reason}")
        if not isinstance(reviewed_hash, str) or reviewed_hash != sha256_hex(diff):
            raise ReleaseError("补丁内容与独立审查版本不一致，不能发布")
        metadata = checks.get("metadata")
        if not isinstance(metadata, dict) or metadata.get("gate_version") != GATE_VERSION:
            raise ReleaseError("检查结果缺少 0G 门禁版本，不能发布")
        if metadata.get("candidate_diff_hash") != sha256_hex(diff):
            raise ReleaseError("检查结果与候选补丁哈希不一致，不能发布")
        if not metadata.get("candidate_version_hash") or not metadata.get("base_commit"):
            raise ReleaseError("检查结果缺少候选版本或基线版本，不能发布")
        if metadata.get("base_commit") != git_head(self.settings.base_dir):
            raise ReleaseError("受检基线版本已变化，不能发布")
        if metadata.get("baseline_fingerprint") != baseline_fingerprint(self.settings.base_dir):
            raise ReleaseError("行为基线或计量边界已变化，不能发布")
        if not any(item.get("name") == "behavior_baseline" and item.get("ok") is True
                   for item in checks.get("results", []) if isinstance(item, dict)):
            raise ReleaseError("检查结果缺少固定离线行为回归，不能发布")
        evidence = assess_real_evidence(self.settings, diff, metadata)
        if evidence.get("required") and not evidence.get("ok"):
            if evidence.get("status") == "missing":
                raise EvidenceMissingError("真实模型评测证据缺失，候选保留但不能发布")
            raise ReleaseError(f"真实模型评测证据无效：{evidence.get('reason', '未知原因')}")
        return run, request, diff

    def _run_git(
        self, args: list[str], *, diff: bytes | None = None, cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd or self.settings.base_dir,
            input=diff,
            capture_output=True,
            timeout=60,
            check=False,
        )
        return subprocess.CompletedProcess(
            result.args, result.returncode, result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"),
        )

    @staticmethod
    def _sync_directory(path: Path) -> None:
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    @staticmethod
    def _durable_write_bytes(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{new_id('tmp')}")
        try:
            with temporary.open("wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            ReleaseManager._sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _file_signature(path: Path) -> dict[str, Any]:
        if path.is_symlink():
            raise ReleaseError(f"补丁目标是符号链接：{path}")
        if not path.exists():
            return {"exists": False, "sha256": None}
        if not path.is_file():
            raise ReleaseError(f"补丁目标不是普通文件：{path}")
        return {
            "exists": True,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }

    @staticmethod
    def _reject_symlink_components(relative: str, root: Path) -> None:
        current = root.resolve()
        for part in PurePosixPath(relative.replace("\\", "/")).parts:
            current = current / part
            if current.is_symlink():
                raise ReleaseError(f"补丁目标包含符号链接：{relative}")

    def _install_file(self, path: Path, content: bytes | None, mode: int | None) -> None:
        if content is None:
            path.unlink(missing_ok=True)
            self._sync_directory(path.parent)
            parent = path.parent
            root = self.settings.base_dir.resolve()
            while parent != root:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{new_id('tmp')}")
        try:
            with temporary.open("wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if mode is not None:
                os.chmod(temporary, mode)
            temporary.replace(path)
            self._sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)

    def _load_application(
        self, directory: Path,
    ) -> tuple[Path, dict[str, Any]]:
        journal_path = directory / "journal.json"
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RecoveryRequiredError(f"补丁应用日志损坏：{journal_path}") from exc
        if not isinstance(journal, dict) or not _ID.fullmatch(str(directory.name)):
            raise RecoveryRequiredError("补丁应用日志格式无效")
        if journal.get("status") not in {
            "prepared", "committing", "committed", "rolled_back", "aborted", "conflict",
        }:
            raise RecoveryRequiredError("补丁应用日志状态无效")
        files = journal.get("files")
        if not isinstance(files, list) or not files:
            raise RecoveryRequiredError("补丁应用日志文件清单无效")
        for index, item in enumerate(files):
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise RecoveryRequiredError("补丁应用日志文件记录无效")
            validate_patch_paths([item["path"]], self.settings.base_dir)
            for phase in ("before", "after"):
                exists = item.get(f"{phase}_exists")
                digest = item.get(f"{phase}_sha256")
                if not isinstance(exists, bool):
                    raise RecoveryRequiredError("补丁应用日志存在性标记无效")
                if exists != isinstance(digest, str) or (
                    exists and (len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest))
                ):
                    raise RecoveryRequiredError("补丁应用日志摘要无效")
                if exists:
                    backup = directory / phase / f"{index:06d}"
                    if not backup.is_file() or hashlib.sha256(backup.read_bytes()).hexdigest() != digest:
                        raise RecoveryRequiredError(f"补丁应用日志备份损坏：{backup}")
        return directory, journal

    def _application_directories(self) -> list[Path]:
        if not self.transactions_dir.is_dir():
            return []
        return sorted(
            path for path in self.transactions_dir.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )

    def _application_for_run(
        self, run_id: str,
    ) -> tuple[Path, dict[str, Any]] | None:
        if not _ID.fullmatch(run_id):
            return None
        matches: list[tuple[Path, dict[str, Any]]] = []
        for directory in self._application_directories():
            journal_path = directory / "journal.json"
            try:
                preview = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(preview, dict) and preview.get("run_id") == run_id:
                loaded_directory, journal = self._load_application(directory)
                matches.append((loaded_directory, journal))
        if not matches:
            return None
        return max(matches, key=lambda item: str(item[1].get("created_at") or ""))

    def _restore_application_files(
        self, directory: Path, journal: dict[str, Any],
    ) -> None:
        actions: list[tuple[Path, bytes | None, int | None]] = []
        conflicts: list[str] = []
        for index, item in enumerate(journal["files"]):
            target = resolve_repo_path(item["path"], self.settings.base_dir)
            current = self._file_signature(target)
            before = {"exists": item["before_exists"], "sha256": item["before_sha256"]}
            after = {"exists": item["after_exists"], "sha256": item["after_sha256"]}
            if current == before:
                continue
            if current != after:
                conflicts.append(item["path"])
                continue
            if item["before_exists"]:
                actions.append((
                    target,
                    (directory / "before" / f"{index:06d}").read_bytes(),
                    item.get("before_mode"),
                ))
            else:
                actions.append((target, None, None))
        try:
            for target, content, mode in actions:
                self._install_file(target, content, mode)
            for item in journal["files"]:
                target = resolve_repo_path(item["path"], self.settings.base_dir)
                expected = {"exists": item["before_exists"], "sha256": item["before_sha256"]}
                if self._file_signature(target) != expected and item["path"] not in conflicts:
                    raise RecoveryRequiredError(f"补丁恢复校验失败：{item['path']}")
        except Exception as exc:
            if isinstance(exc, ReleaseError):
                raise
            raise RecoveryRequiredError(f"补丁恢复中断：{exc}") from exc
        if conflicts:
            journal["status"] = "conflict"
            journal["conflicts"] = conflicts
            journal["conflict_at"] = now_iso()
            self._write_json(directory / "journal.json", journal)
            raise ApplicationConflictError(
                "补丁恢复发现并发修改，已保留用户文件：" + "、".join(conflicts)
            )

    def _record_application_conflict(
        self, journal: dict[str, Any], error: Exception,
    ) -> None:
        run_id = str(journal.get("run_id") or "")
        if not _ID.fullmatch(run_id):
            return
        run = self.runs.get(run_id)
        if not run:
            return
        request = self.requests.get(run["request_id"])
        state = self._encoded(run.get("release_result"))
        state.update({
            "status": "recovery_conflict",
            "snapshot_id": journal.get("snapshot_id") or state.get("snapshot_id"),
            "reason": str(error),
        })
        self.runs.finish(run_id, status=run["status"], release_result=state)
        if request:
            try:
                self._audit(
                    "self_update_application_conflict", request, run_id, "APPROVED",
                    str(error), {"snapshot_id": state.get("snapshot_id")},
                )
            except Exception:
                pass
        try:
            self._append_report(run_id, run["status"], str(error))
        except Exception:
            pass
        if (
            journal.get("backend_was_running")
            and not journal.get("conflicts")
            and isinstance(error, ApplicationConflictError)
        ):
            try:
                self.controller.start()
                self.controller.wait_healthy(self.settings.self_update_health_timeout)
            except Exception as restart_exc:
                restart_failure = f"{error}；恢复原后端失败：{restart_exc}"
                state["reason"] = restart_failure
                self.runs.finish(run_id, status=run["status"], release_result=state)
                try:
                    self._append_report(run_id, run["status"], restart_failure)
                except Exception:
                    pass

    def _recover_interrupted_applications(self) -> None:
        for directory in self._application_directories():
            if not (directory / "journal.json").exists():
                shutil.rmtree(directory, ignore_errors=True)
                continue
            directory, journal = self._load_application(directory)
            status = journal["status"]
            if status == "prepared":
                journal["status"] = "aborted"
                journal["aborted_at"] = now_iso()
                self._write_json(directory / "journal.json", journal)
                continue
            if status not in {"committing", "conflict"}:
                continue
            try:
                self._restore_application_files(directory, journal)
                snapshot_id = str(journal.get("snapshot_id") or "")
                if snapshot_id:
                    run = self.runs.get(str(journal["run_id"]))
                    request = self.requests.get(run["request_id"]) if run else None
                    if not run or not request:
                        raise RecoveryRequiredError("中断补丁对应的更新运行不存在")
                    if not (
                        request["status"] == "ROLLED_BACK"
                        and run["status"] == "ROLLED_BACK"
                    ):
                        self._rollback_after_approval(
                            run, request, snapshot_id,
                            "检测到未完成的补丁应用，自动恢复到发布前版本",
                        )
                journal["status"] = "rolled_back"
                journal["recovered_at"] = now_iso()
                self._write_json(directory / "journal.json", journal)
            except ApplicationConflictError as exc:
                self._record_application_conflict(journal, exc)
                raise
            except Exception as exc:
                self._record_application_conflict(journal, exc)
                raise RecoveryRequiredError(f"中断补丁恢复失败：{exc}") from exc

    def _apply_diff(
        self, diff: str, *, run_id: str = "manual",
        request_id: str = "", snapshot_id: str = "",
        backend_was_running: bool = False,
    ) -> None:
        patch = diff.rstrip("\n") + "\n"
        paths = changed_files(diff)
        for relative in paths:
            self._reject_symlink_components(relative, self.settings.base_dir)
        validate_patch_paths(paths, self.settings.base_dir)
        targets = {
            relative: resolve_repo_path(relative, self.settings.base_dir)
            for relative in paths
        }
        originals: dict[str, tuple[dict[str, Any], bytes | None, int | None]] = {}
        for relative, target in targets.items():
            signature = self._file_signature(target)
            content = target.read_bytes() if signature["exists"] else None
            mode = stat.S_IMODE(target.stat().st_mode) if signature["exists"] else None
            originals[relative] = (signature, content, mode)
        self.transactions_dir.mkdir(parents=True, exist_ok=True)
        transaction_id = new_id("apply")
        directory = self.transactions_dir / transaction_id
        directory.mkdir()
        journal: dict[str, Any] = {
            "transaction_id": transaction_id,
            "run_id": run_id,
            "request_id": request_id,
            "snapshot_id": snapshot_id,
            "diff_hash": hashlib.sha256(patch.encode("utf-8")).hexdigest(),
            "created_at": now_iso(),
            "status": "prepared",
            "backend_was_running": backend_was_running,
            "files": [],
        }
        try:
            with tempfile.TemporaryDirectory(prefix=".stage-", dir=directory) as temporary:
                stage = Path(temporary)
                initialized = self._run_git(["init", "--quiet"], cwd=stage)
                if initialized.returncode != 0:
                    raise ReleaseError(f"补丁暂存区初始化失败：{initialized.stderr.strip()}")
                for relative, target in targets.items():
                    staged = stage / relative
                    _, content, mode = originals[relative]
                    if content is not None:
                        staged.parent.mkdir(parents=True, exist_ok=True)
                        staged.write_bytes(content)
                        if mode is not None:
                            os.chmod(staged, mode)
                staged_patch = patch_for_worktree(diff, stage)
                apply = ["-c", "core.autocrlf=false", "apply", "--whitespace=nowarn"]
                checked = self._run_git(
                    [*apply, "--check", "-"], diff=staged_patch, cwd=stage,
                )
                if checked.returncode != 0:
                    raise ReleaseError(f"正式补丁预检失败：{checked.stderr.strip()}")
                applied = self._run_git(
                    [*apply, "-"], diff=staged_patch, cwd=stage,
                )
                if applied.returncode != 0:
                    raise ReleaseError(f"正式补丁暂存失败：{applied.stderr.strip()}")
                for index, (relative, target) in enumerate(targets.items()):
                    before, original_content, original_mode = originals[relative]
                    staged = stage / relative
                    after = self._file_signature(staged)
                    item: dict[str, Any] = {
                        "path": relative,
                        "before_exists": before["exists"],
                        "before_sha256": before["sha256"],
                        "after_exists": after["exists"],
                        "after_sha256": after["sha256"],
                    }
                    if before["exists"]:
                        self._durable_write_bytes(
                            directory / "before" / f"{index:06d}", original_content,
                        )
                        item["before_mode"] = original_mode
                    if after["exists"]:
                        content = staged.read_bytes()
                        self._durable_write_bytes(directory / "after" / f"{index:06d}", content)
                        item["after_mode"] = stat.S_IMODE(staged.stat().st_mode)
                    journal["files"].append(item)
            self._write_json(directory / "journal.json", journal)
            journal["status"] = "committing"
            journal["committing_at"] = now_iso()
            self._write_json(directory / "journal.json", journal)
            for item in journal["files"]:
                target = resolve_repo_path(item["path"], self.settings.base_dir)
                before = {"exists": item["before_exists"], "sha256": item["before_sha256"]}
                if self._file_signature(target) != before:
                    raise ApplicationConflictError(
                        f"补丁应用前文件已被并发修改：{item['path']}"
                    )
            for index, item in enumerate(journal["files"]):
                target = resolve_repo_path(item["path"], self.settings.base_dir)
                before = {"exists": item["before_exists"], "sha256": item["before_sha256"]}
                if self._file_signature(target) != before:
                    raise ApplicationConflictError(
                        f"补丁应用期间文件已被并发修改：{item['path']}"
                    )
                if item["after_exists"]:
                    content = (directory / "after" / f"{index:06d}").read_bytes()
                    self._install_file(target, content, item.get("after_mode"))
                else:
                    self._install_file(target, None, None)
            for item in journal["files"]:
                target = resolve_repo_path(item["path"], self.settings.base_dir)
                after = {"exists": item["after_exists"], "sha256": item["after_sha256"]}
                if self._file_signature(target) != after:
                    raise ApplicationConflictError(
                        f"补丁应用后文件校验失败：{item['path']}"
                    )
            journal["status"] = "committed"
            journal["committed_at"] = now_iso()
            self._write_json(directory / "journal.json", journal)
        except Exception as exc:
            if not journal["files"]:
                shutil.rmtree(directory, ignore_errors=True)
                if isinstance(exc, ReleaseError):
                    raise
                raise ReleaseError(f"正式补丁应用失败：{exc}") from exc
            try:
                self._restore_application_files(directory, journal)
                journal["status"] = "rolled_back"
                journal["rolled_back_at"] = now_iso()
                self._write_json(directory / "journal.json", journal)
            except Exception as rollback_error:
                self._record_application_conflict(journal, rollback_error)
                if isinstance(rollback_error, ApplicationConflictError):
                    raise
                raise RecoveryRequiredError(
                    f"正式补丁应用失败且恢复未完成：{exc}；{rollback_error}"
                ) from rollback_error
            if isinstance(exc, ApplicationConflictError):
                self._record_application_conflict(journal, exc)
            if isinstance(exc, ReleaseError):
                raise
            raise ReleaseError(f"正式补丁应用失败：{exc}") from exc

    def _ensure_diff_applied(
        self, diff: str, *, run_id: str = "manual",
        request_id: str = "", snapshot_id: str = "",
        backend_was_running: bool = False,
    ) -> None:
        patch = patch_for_worktree(diff, self.settings.base_dir, reverse=True)
        reversed_check = self._run_git(
            ["-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", "--reverse", "--check", "-"],
            diff=patch,
        )
        if reversed_check.returncode == 0:
            return
        self._apply_diff(
            diff, run_id=run_id, request_id=request_id, snapshot_id=snapshot_id,
            backend_was_running=backend_was_running,
        )

    def _write_json(self, path: Path, payload: dict[str, Any]) -> None:
        content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self._durable_write_bytes(path, content)

    def _archive_code(self, destination: Path) -> None:
        root = self.settings.base_dir.resolve()
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
            for directory, dirs, files in os.walk(root):
                dirs[:] = [
                    name for name in dirs
                    if name not in _CODE_IGNORES
                    and not (name.startswith(".env") or name == "third_party")
                ]
                base = Path(directory)
                for name in files:
                    if name.startswith(".env") or name.endswith((".db", ".pyc")):
                        continue
                    path = base / name
                    if path.is_symlink():
                        try:
                            path.resolve(strict=True).relative_to(root)
                        except (OSError, ValueError):
                            continue
                    if path.is_file():
                        archive.write(path, path.relative_to(root).as_posix())

    def _create_snapshot(
        self, run: dict[str, Any], request: dict[str, Any], diff: str,
    ) -> tuple[str, Path, dict[str, Any]]:
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        snapshot_id = new_id("release")
        temporary = self.releases_dir / f".{snapshot_id}.tmp"
        final = self.releases_dir / snapshot_id
        temporary.mkdir()
        backup_file: Path | None = None
        try:
            self._archive_code(temporary / "code.zip")
            with zipfile.ZipFile(temporary / "code.zip") as archive:
                corrupted = archive.testzip()
            if corrupted is not None:
                raise ReleaseError(f"发布代码快照可读性检查失败：{corrupted}")
            backup_file = self.backups.create(label=f"self_update_{run['id']}")
            database_file = temporary / "database.db"
            backup_file.replace(database_file)
            connection = sqlite3.connect(database_file)
            try:
                result = connection.execute("PRAGMA quick_check").fetchone()
                table_count = connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
            finally:
                connection.close()
            if not result or result[0] != "ok" or not table_count:
                raise ReleaseError("发布数据库快照完整性检查失败")
            metadata = {
                "snapshot_id": snapshot_id,
                "run_id": run["id"],
                "request_id": request["id"],
                "created_at": now_iso(timespec="microseconds"),
                "changed_files": changed_files(diff),
                "status": "ready",
                "database": "database.db",
                "code_archive": "code.zip",
            }
            self._write_json(temporary / "metadata.json", metadata)
            temporary.replace(final)
            self._prune_snapshots()
            return snapshot_id, final, metadata
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            if backup_file is not None and backup_file.exists():
                backup_file.unlink(missing_ok=True)
            raise

    def _snapshots(self) -> list[tuple[Path, dict[str, Any]]]:
        candidates: list[tuple[Path, dict[str, Any]]] = []
        if self.releases_dir.is_dir():
            for path in self.releases_dir.iterdir():
                if not path.is_dir() or path.name.startswith("."):
                    continue
                try:
                    candidates.append(self._load_snapshot(path.name))
                except ReleaseError:
                    continue
        return sorted(
            candidates, key=lambda item: item[1].get("created_at", ""), reverse=True
        )

    def _prune_snapshots(self) -> None:
        keep = max(1, int(self.settings.self_update_backup_keep))
        for path, _ in self._snapshots()[keep:]:
            shutil.rmtree(path)

    def _load_snapshot(self, snapshot_id: str) -> tuple[Path, dict[str, Any]]:
        if not _ID.fullmatch(snapshot_id):
            raise ReleaseError("非法版本 ID")
        path = self.releases_dir / snapshot_id
        metadata_path = path / "metadata.json"
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReleaseError("版本快照不存在或元数据损坏") from exc
        if not isinstance(metadata, dict) or metadata.get("snapshot_id") != snapshot_id:
            raise ReleaseError("版本快照元数据不匹配")
        if metadata.get("code_archive") != "code.zip":
            raise ReleaseError("版本快照代码归档路径无效")
        if metadata.get("database") != "database.db":
            raise ReleaseError("版本快照数据库路径无效")
        if metadata.get("status") not in {"ready", "applied", "rolled_back", "rollback_failed"}:
            raise ReleaseError("版本快照状态无效")
        changed = metadata.get("changed_files")
        if not isinstance(changed, list) or any(not isinstance(item, str) for item in changed):
            raise ReleaseError("版本快照变更文件清单无效")
        if not (path / "code.zip").is_file() or not (path / "database.db").is_file():
            raise ReleaseError("版本快照文件不完整")
        return path, metadata

    def _latest_snapshot(self) -> tuple[Path, dict[str, Any]]:
        snapshots = self._snapshots()
        if not snapshots:
            raise ReleaseError("没有可回滚的版本快照")
        return snapshots[0]

    def _snapshot_for_run(self, run_id: str) -> tuple[Path, dict[str, Any]]:
        if not _ID.fullmatch(run_id):
            raise ReleaseError("非法运行 ID")
        matches = [item for item in self._snapshots() if item[1].get("run_id") == run_id]
        if not matches:
            raise ReleaseError("该运行没有版本快照")
        return matches[0]

    def _set_snapshot_status(self, snapshot_id: str, status: str) -> None:
        path, metadata = self._load_snapshot(snapshot_id)
        metadata["status"] = status
        metadata[f"{status}_at"] = now_iso()
        self._write_json(path / "metadata.json", metadata)

    def _restore_code(
        self,
        snapshot: Path,
        metadata: dict[str, Any],
        allowed_signatures: dict[str, set[tuple[bool, str | None]]] | None = None,
    ) -> None:
        archive_path = snapshot / str(metadata["code_archive"])
        changed = [str(relative) for relative in metadata.get("changed_files", [])]
        with zipfile.ZipFile(archive_path) as archive:
            names = set(archive.namelist())
            if allowed_signatures is not None:
                if set(allowed_signatures) != set(changed):
                    raise RecoveryRequiredError("补丁日志与版本快照的变更文件不一致")
                conflicts: list[str] = []
                for relative in changed:
                    validate_patch_paths([relative], self.settings.base_dir)
                    target = resolve_repo_path(relative, self.settings.base_dir)
                    if relative in names:
                        snapshot_signature = {
                            "exists": True,
                            "sha256": hashlib.sha256(archive.read(relative)).hexdigest(),
                        }
                    else:
                        snapshot_signature = {"exists": False, "sha256": None}
                    expected_before = (
                        snapshot_signature["exists"], snapshot_signature["sha256"],
                    )
                    current = self._file_signature(target)
                    current_signature = (current["exists"], current["sha256"])
                    if current_signature not in allowed_signatures[relative]:
                        conflicts.append(relative)
                    if expected_before not in allowed_signatures[relative]:
                        raise RecoveryRequiredError(
                            f"补丁日志与快照的原始文件不一致：{relative}"
                        )
                if conflicts:
                    raise ApplicationConflictError(
                        "回滚发现并发修改，已保留用户文件：" + "、".join(conflicts)
                    )

            for relative in changed:
                validate_patch_paths([relative], self.settings.base_dir)
                target = resolve_repo_path(relative, self.settings.base_dir)
                if relative in names:
                    info = archive.getinfo(relative)
                    mode = stat.S_IMODE(info.external_attr >> 16) or None
                    self._install_file(target, archive.read(relative), mode)
                else:
                    self._install_file(target, None, None)
                    parent = target.parent
                    while parent != self.settings.base_dir.resolve():
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent

            for relative in changed:
                target = resolve_repo_path(relative, self.settings.base_dir)
                if relative in names:
                    expected = {
                        "exists": True,
                        "sha256": hashlib.sha256(archive.read(relative)).hexdigest(),
                    }
                else:
                    expected = {"exists": False, "sha256": None}
                if self._file_signature(target) != expected:
                    raise RecoveryRequiredError(f"版本回滚校验失败：{relative}")

    def _restore_snapshot(self, snapshot_id: str) -> None:
        snapshot, metadata = self._load_snapshot(snapshot_id)
        allowed_signatures: dict[str, set[tuple[bool, str | None]]] | None = None
        application = self._application_for_run(str(metadata.get("run_id") or ""))
        if application is not None:
            _, journal = application
            allowed_signatures = {
                item["path"]: {
                    (item["before_exists"], item["before_sha256"]),
                    (item["after_exists"], item["after_sha256"]),
                }
                for item in journal["files"]
            }
        try:
            self.controller.stop()
            self._restore_code(snapshot, metadata, allowed_signatures)
            self.backups.restore(snapshot / str(metadata["database"]))
        except (ApplicationConflictError, RecoveryRequiredError):
            raise
        except Exception as exc:
            try:
                self.controller.start()
            except Exception as restart_exc:
                raise ReleaseError(f"{exc}；回滚后恢复后端失败：{restart_exc}") from exc
            raise
        self.controller.start()

    def _append_report(
        self, run_id: str, status: str, reason: str, *, automatic: bool = False,
    ) -> None:
        self.reports.append_resolution(
            run_id, status=status, reason=reason, automatic=automatic
        )

    def _reject_pending(
        self, run: dict[str, Any], request: dict[str, Any], reason: str,
        *, automatic: bool = False,
    ) -> None:
        if request["status"] == "PENDING_HUMAN":
            self.requests.transition(request["id"], "REJECTED", reject_reason=reason)
        self.runs.finish(
            run["id"], status="REJECTED",
            release_result={
                "status": "rejected", "reason": reason,
                "approval_mode": "automatic" if automatic else "manual",
            },
        )
        self._append_report(run["id"], "REJECTED", reason, automatic=automatic)
        self._audit(
            "self_update_release_rejected", request, run["id"], "REJECT", reason,
            actor="self_update_auto" if automatic else "self_update_release",
        )

    def _verify_recovery_health(
        self, run: dict[str, Any], reason: str,
    ) -> None:
        try:
            self.controller.wait_healthy(self.settings.self_update_health_timeout)
        except Exception as exc:
            state = self._encoded(run.get("release_result"))
            state.update({
                "status": "recovery_health_failed",
                "reason": f"{reason}；恢复后端健康检查失败：{exc}",
            })
            self.runs.finish(run["id"], status=run["status"], release_result=state)
            raise ReleaseError(state["reason"]) from exc

    def recover_interrupted_release_locked(
        self, run_id: str, reason: str,
    ) -> None:
        self._recover_interrupted_applications()
        if not _ID.fullmatch(run_id):
            return
        run = self.runs.get(run_id)
        request = self.requests.get(run["request_id"]) if run else None
        if not run or not request:
            return
        if request["status"] == "ROLLED_BACK" and run["status"] == "ROLLED_BACK":
            self._verify_recovery_health(run, reason)
            return
        if request["status"] != "APPROVED" or run["status"] != "APPROVED":
            return
        state = self._encoded(run.get("release_result"))
        if state.get("status") == "rollback_failed":
            raise RecoveryRequiredError("上次回滚失败，请先执行 rollback")
        snapshot_id = state.get("snapshot_id")
        if snapshot_id:
            self._rollback_after_approval(
                run, request, str(snapshot_id), reason, automatic=True,
            )
            self._verify_recovery_health(self.runs.get(run_id), reason)
            return
        if not self.controller.health():
            self.controller.start()
        self._verify_recovery_health(run, reason)
        state.update({
            "status": "interrupted",
            "interrupted_at": now_iso(),
            "interrupted_reason": reason,
        })
        self.runs.finish(run["id"], status="APPROVED", release_result=state)

    @staticmethod
    def _human_confirmed(
        review: dict[str, Any],
        run_id: str,
        *,
        diff_hash: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        confirmation = review.get("human_confirmation")
        if not (
            isinstance(confirmation, dict)
            and confirmation.get("run_id") == run_id
            and confirmation.get("confirmed") is True
        ):
            return False
        if diff_hash is not None and confirmation.get("candidate_diff_hash") not in {None, diff_hash}:
            return False
        if isinstance(metadata, dict):
            for key in ("candidate_version_hash", "base_commit", "baseline_fingerprint"):
                bound = confirmation.get(key)
                if bound is not None and bound != metadata.get(key):
                    return False
        return True

    def _record_human_confirmation_locked(self, run_id: str, confirmation: str) -> None:
        if not _ID.fullmatch(run_id) or confirmation != run_id:
            raise ReleaseError("人工确认必须与运行 ID 完全一致")
        run, request, diff = self._load_approved_run(run_id)
        if not run or not request or request["status"] != "PENDING_HUMAN" \
                or run["status"] != "PENDING_HUMAN":
            raise ReleaseError("只有 PENDING_HUMAN 运行可以人工确认")
        checks = self._encoded(run.get("test_result"))
        metadata = checks.get("metadata") if isinstance(checks.get("metadata"), dict) else {}
        review = self._encoded(run.get("review_result"))
        review["human_confirmation"] = {
            "run_id": run_id,
            "confirmed": True,
            "confirmed_at": now_iso(),
            "candidate_diff_hash": sha256_hex(diff),
            "candidate_version_hash": metadata.get("candidate_version_hash"),
            "base_commit": metadata.get("base_commit"),
            "baseline_fingerprint": metadata.get("baseline_fingerprint"),
        }
        self.runs.finish(run_id, status="PENDING_HUMAN", review_result=review)
        self._audit(
            "self_update_human_confirmed", request, run_id, "CONFIRM",
            "人工确认候选版本与评测证据绑定",
        )

    def record_human_confirmation(self, run_id: str, confirmation: str) -> dict[str, Any]:
        with UpdateLock(self.lock_path):
            self._recover_interrupted_applications()
            self._record_human_confirmation_locked(run_id, confirmation)
            return self.runs.get(run_id) or {}

    def approve(self, run_id: str, confirmation: str | None = None) -> ReleaseResult:
        with UpdateLock(self.lock_path):
            self._recover_interrupted_applications()
            if confirmation is not None:
                if confirmation != run_id:
                    raise ReleaseError("人工确认必须与运行 ID 完全一致")
                run = self.runs.get(run_id) if _ID.fullmatch(run_id) else None
                request = self.requests.get(run["request_id"]) if run else None
                if run and request and request["status"] == "PENDING_HUMAN" \
                        and run["status"] == "PENDING_HUMAN":
                    self._record_human_confirmation_locked(run_id, confirmation)
            return self._approve_locked(run_id)

    def approve_automatic_locked(self, run_id: str) -> ReleaseResult | None:
        self._recover_interrupted_applications()
        if not self.settings.self_update_auto_apply or self.is_auto_apply_halted():
            return None
        try:
            run, request, diff = self._load_approved_run(run_id)
        except (EvidenceMissingError, ReviewPendingError):
            return None
        except Exception as exc:
            run = self.runs.get(run_id) if _ID.fullmatch(run_id) else None
            request = self.requests.get(run["request_id"]) if run else None
            if run and request and request["status"] == "PENDING_HUMAN":
                self._reject_pending(run, request, str(exc), automatic=True)
            raise ReleaseError(str(exc)) from exc
        if (
            request["status"] != "PENDING_HUMAN"
            or run["status"] != "PENDING_HUMAN"
            or request["risk_level"] != "LOW"
        ):
            return None
        checks = self._encoded(run.get("test_result"))
        metadata = checks.get("metadata") if isinstance(checks.get("metadata"), dict) else {}
        review = self._encoded(run.get("review_result"))
        if not self._human_confirmed(review, run_id, diff_hash=sha256_hex(diff), metadata=metadata):
            return None
        if any(
            not isinstance(review.get(field), list) or review[field]
            for field in ("out_of_scope_changes", "side_effects", "concerns")
        ):
            return None
        return self._approve_locked(
            run_id, automatic=True, loaded=(run, request, diff)
        )

    def _approve_locked(
        self,
        run_id: str,
        *,
        automatic: bool = False,
        loaded: tuple[dict[str, Any], dict[str, Any], str] | None = None,
    ) -> ReleaseResult:
        if _ID.fullmatch(run_id):
            existing_run = self.runs.get(run_id)
            existing_request = (
                self.requests.get(existing_run["request_id"]) if existing_run else None
            )
            existing_state = self._encoded(
                existing_run.get("release_result") if existing_run else None
            )
            if (
                existing_request and existing_request["status"] == "APPLIED"
                and existing_run["status"] == "APPLIED"
                and existing_state.get("status") == "applied"
            ):
                return ReleaseResult(
                    True, "APPLIED", run_id, str(existing_state.get("snapshot_id") or ""),
                    "该运行已完成发布",
                )
        try:
            run, request, diff = loaded or self._load_approved_run(run_id)
        except (EvidenceMissingError, ReviewPendingError):
            raise
        except Exception as exc:
            run = self.runs.get(run_id) if _ID.fullmatch(run_id) else None
            request = self.requests.get(run["request_id"]) if run else None
            if run and request and request["status"] == "PENDING_HUMAN":
                self._reject_pending(run, request, str(exc), automatic=automatic)
            raise ReleaseError(str(exc)) from exc

        checks = self._encoded(run.get("test_result"))
        metadata = checks.get("metadata") if isinstance(checks.get("metadata"), dict) else {}
        review = self._encoded(run.get("review_result"))
        if not self._human_confirmed(review, run_id, diff_hash=sha256_hex(diff), metadata=metadata):
            raise ReleaseError("缺少有效人工确认或确认版本已失效，候选保留但不能发布")

        pending = request["status"] == "PENDING_HUMAN"
        if not pending and request["status"] != "APPROVED":
            raise ReleaseError(f"需求单当前状态不能发布：{request['status']}")
        if run["status"] not in {"PENDING_HUMAN", "APPROVED"}:
            raise ReleaseError(f"运行当前状态不能发布：{run['status']}")
        release_state = self._encoded(run.get("release_result")).get("status")
        if release_state == "rollback_failed":
            raise ReleaseError("上次回滚失败，请先执行 rollback")

        if pending:
            self._audit(
                "self_update_auto_approved" if automatic else "self_update_release_approved",
                request, run_id, "APPROVED",
                "低风险自我更新补丁自动批准" if automatic else "人工批准自我更新补丁",
                actor="self_update_auto" if automatic else "self_update_release",
            )
            with self.db.transaction(immediate=True):
                self.requests.transition(request["id"], "APPROVED")
                self.runs.finish(
                    run_id, status="APPROVED",
                    release_result={
                        "status": "auto_approved" if automatic else "approved",
                        "approval_mode": "automatic" if automatic else "manual",
                    },
                )
            run, request = self.runs.get(run_id), self.requests.get(request["id"])

        snapshot_id: str | None = None
        if not pending:
            try:
                _, existing_snapshot = self._snapshot_for_run(run_id)
                snapshot_id = str(existing_snapshot["snapshot_id"])
            except ReleaseError:
                pass

        was_running = self.controller.health()
        try:
            self.controller.stop()
        except Exception as exc:
            restart_error = ""
            if was_running:
                try:
                    self.controller.start()
                except Exception as restart_exc:
                    restart_error = f"；恢复后端失败：{restart_exc}"
            self.runs.finish(
                run_id, status="APPROVED",
                release_result={
                    "status": "stop_failed", "reason": str(exc) + restart_error,
                },
            )
            raise ReleaseError(f"停止后端失败：{exc}{restart_error}") from exc

        if snapshot_id is None:
            try:
                snapshot_id, _, _ = self._create_snapshot(run, request, diff)
            except Exception as exc:
                restart_error = ""
                if was_running:
                    try:
                        self.controller.start()
                    except Exception as restart_exc:
                        restart_error = f"；恢复后端失败：{restart_exc}"
                self.runs.finish(
                    run_id, status="APPROVED",
                    release_result={
                        "status": "backup_failed", "reason": str(exc) + restart_error,
                    },
                )
                raise ReleaseError(f"创建发布快照失败：{exc}{restart_error}") from exc

        try:
            self.runs.finish(
                run_id, status="APPROVED",
                release_result={
                    "status": "applying", "snapshot_id": snapshot_id,
                    "approval_mode": "automatic" if automatic else "manual",
                },
            )
            self._ensure_diff_applied(
                diff, run_id=run_id, request_id=request["id"],
                snapshot_id=snapshot_id, backend_was_running=was_running,
            )
            self.controller.start()
            self.controller.wait_healthy(self.settings.self_update_health_timeout)
            self.controller.chat(
                "这是一条自我更新发布后的首次对话检查，请只回复：连接正常。",
                f"self-update-release-{run_id}",
            )
            self._audit(
                "self_update_applied", request, run_id, "APPLIED",
                "自我更新补丁已生效并通过健康与对话检查",
                {
                    "snapshot_id": snapshot_id,
                    "approval_mode": "automatic" if automatic else "manual",
                },
                actor="self_update_auto" if automatic else "self_update_release",
            )
            self._append_report(
                run_id, "APPLIED", "健康检查与首次对话检查通过",
                automatic=automatic,
            )
            self._set_snapshot_status(snapshot_id, "applied")
            with self.db.transaction(immediate=True):
                self.requests.transition(request["id"], "APPLIED")
                self.runs.finish(
                    run_id, status="APPLIED",
                    release_result={
                        "status": "applied", "snapshot_id": snapshot_id,
                        "approval_mode": "automatic" if automatic else "manual",
                        "applied_at": now_iso(),
                    },
                )
        except (ApplicationConflictError, RecoveryRequiredError):
            raise
        except Exception as exc:
            return self._rollback_after_approval(
                run, request, snapshot_id, f"发布验证失败：{exc}",
                automatic=automatic,
            )
        return ReleaseResult(True, "APPLIED", run_id, snapshot_id)

    def _rollback_after_approval(
        self, run: dict[str, Any], request: dict[str, Any],
        snapshot_id: str, reason: str, *, automatic: bool = False,
    ) -> ReleaseResult:
        try:
            self._restore_snapshot(snapshot_id)
            self._audit(
                "self_update_rollback_completed", request, run["id"], "ROLLED_BACK",
                reason, {"snapshot_id": snapshot_id},
                actor="self_update_auto" if automatic else "self_update_release",
            )
            self._append_report(
                run["id"], "ROLLED_BACK", reason, automatic=automatic
            )
            self._set_snapshot_status(snapshot_id, "rolled_back")
            with self.db.transaction(immediate=True):
                self.requests.transition(request["id"], "ROLLED_BACK")
                self.runs.finish(
                    run["id"], status="ROLLED_BACK",
                    release_result={
                        "status": "rolled_back", "snapshot_id": snapshot_id,
                        "approval_mode": "automatic" if automatic else "manual",
                        "reason": reason, "rolled_back_at": now_iso(),
                    },
                )
            return ReleaseResult(False, "ROLLED_BACK", run["id"], snapshot_id, reason)
        except Exception as rollback_error:
            failure = f"{reason}；自动回滚失败：{rollback_error}"
            diagnostic_path: str | None = None
            try:
                diagnostic_path = str(self._halt_auto_apply(run, request, snapshot_id, failure))
            except Exception:
                pass
            self.runs.finish(
                run["id"], status="APPROVED",
                release_result={
                    "status": "rollback_failed", "snapshot_id": snapshot_id,
                    "approval_mode": "automatic" if automatic else "manual",
                    "reason": failure,
                    "auto_apply_halted": True,
                    "diagnostic_path": diagnostic_path,
                },
            )
            try:
                self._set_snapshot_status(snapshot_id, "rollback_failed")
                self._append_report(
                    run["id"], "APPROVED", failure, automatic=automatic
                )
                self._audit(
                    "self_update_rollback_failed", request, run["id"], "APPROVED",
                    failure, {"snapshot_id": snapshot_id, "diagnostic_path": diagnostic_path},
                    actor="self_update_auto" if automatic else "self_update_release",
                )
            except Exception:
                pass
            raise ReleaseError(failure) from rollback_error

    def rollback(self, run_id: str | None = None) -> ReleaseResult:
        with UpdateLock(self.lock_path):
            self._recover_interrupted_applications()
            if run_id:
                snapshot, metadata = self._snapshot_for_run(run_id)
                snapshot_id = str(metadata["snapshot_id"])
                if snapshot != self._latest_snapshot()[0]:
                    raise ReleaseError("只能回滚最新版本快照")
            else:
                snapshot, metadata = self._latest_snapshot()
                snapshot_id = str(metadata["snapshot_id"])
            run = self.runs.get(str(metadata["run_id"]))
            if run is None:
                raise ReleaseError("快照对应的更新运行不存在")
            request = self.requests.get(run["request_id"])
            if request is None:
                raise ReleaseError("快照对应的需求单不存在")
            if request["status"] not in {"APPLIED", "APPROVED", "ROLLED_BACK"}:
                raise ReleaseError(f"需求单当前状态不能回滚：{request['status']}")
            if request["status"] == "ROLLED_BACK":
                return ReleaseResult(False, "ROLLED_BACK", run["id"], snapshot_id)
            allowed = {"applied", "rollback_failed"}
            if request["status"] == "APPROVED":
                allowed.update({"ready", "applied"})
            if metadata.get("status") not in allowed:
                raise ReleaseError("该快照当前不是已生效或待重试回滚状态")
            try:
                self._restore_snapshot(snapshot_id)
                self._audit(
                    "self_update_rollback_completed", request, run["id"], "ROLLED_BACK",
                    "人工回滚到上一个版本", {"snapshot_id": snapshot_id},
                )
                self._append_report(run["id"], "ROLLED_BACK", "人工回滚到上一个版本")
                self._set_snapshot_status(snapshot_id, "rolled_back")
                if self.halt_path.is_file() and not any(
                    item[1].get("status") == "rollback_failed" for item in self._snapshots()
                ):
                    self.halt_path.unlink(missing_ok=True)
                with self.db.transaction(immediate=True):
                    self.requests.transition(request["id"], "ROLLED_BACK")
                    self.runs.finish(
                        run["id"], status="ROLLED_BACK",
                        release_result={
                            "status": "rolled_back", "snapshot_id": snapshot_id,
                            "reason": "manual", "rolled_back_at": now_iso(),
                        },
                    )
            except Exception as exc:
                reason = f"手动回滚失败：{exc}"
                diagnostic_path: str | None = None
                try:
                    diagnostic_path = str(self._halt_auto_apply(run, request, snapshot_id, reason))
                except Exception:
                    pass
                self.runs.finish(
                    run["id"], status=run["status"],
                    release_result={
                        "status": "rollback_failed", "snapshot_id": snapshot_id,
                        "reason": reason,
                        "auto_apply_halted": True,
                        "diagnostic_path": diagnostic_path,
                    },
                )
                try:
                    self._set_snapshot_status(snapshot_id, "rollback_failed")
                    self._append_report(run["id"], run["status"], reason)
                    self._audit(
                        "self_update_rollback_failed", request, run["id"], run["status"],
                        reason, {"snapshot_id": snapshot_id, "diagnostic_path": diagnostic_path},
                    )
                except Exception:
                    pass
                raise ReleaseError(reason) from exc
            return ReleaseResult(False, "ROLLED_BACK", run["id"], snapshot_id)
