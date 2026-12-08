"""Hard path and change-size rules for nightly self-updates."""
from __future__ import annotations

import ast
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Iterable

DEFAULT_MAX_FILES = 5
DEFAULT_MAX_NET_LINES = 300

ALLOWED_ROOTS = (
    "language",
    "interaction",
    "scripts/qq_bridge.py",
    "scripts/qq_group.py",
    "scripts/qq_proactive.py",
)

PROTECTED_ROOTS = (
    "memory",
    "mfrs",
    "memory_sovereignty",
    "data",
    "judgment",
    "guardian",
    "ais",
    "blackbox",
    "permissions",
    "storage",
    "self_update",
    "tests/self_update",
    "tests/fixtures/behavior_images",
    "model",
)

PROTECTED_FILES = (
    "config/settings.py",
    "config/personality_config.py",
    "core/elysia.py",
    "core/subject_manager.py",
    "core/subject_state.py",
    "personality/personality_manager.py",
    "scripts/install_nightly_task.ps1",
    "scripts/evaluate_behavior_baseline.py",
    "scripts/model_usage_report.py",
    "tests/test_behavior_baseline.py",
    "tests/fixtures/behavior_baseline_30.jsonl",
    "tests/fixtures/behavior_baseline_30.schema.json",
    "tests/fixtures/behavior_baseline_0f_review.json",
)


@dataclass(frozen=True, slots=True)
class ChangeMetrics:
    files: int
    added_lines: int
    deleted_lines: int

    @property
    def net_lines(self) -> int:
        return self.added_lines - self.deleted_lines


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    allowed: bool
    reason: str = ""


def _normalized_path(path: str) -> str:
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise ValueError(f"无效补丁路径：{path!r}")
    if any(ord(character) < 32 for character in path):
        raise ValueError(f"补丁路径包含控制字符：{path!r}")
    normalized = path.replace("\\", "/")
    if ".." in PurePosixPath(normalized).parts:
        raise ValueError(f"禁止路径穿越：{path}")
    return normalized


def _candidate(path: str, root: Path) -> tuple[Path, Path]:
    if isinstance(path, Path):
        path = str(path)
    normalized = _normalized_path(path)
    windows = PureWindowsPath(path)
    repo = root.resolve()
    if windows.drive:
        if os.name != "nt":
            raise ValueError(f"Windows 绝对路径无法在当前平台校验：{path}")
        candidate = Path(windows.anchor) / Path(*windows.parts[1:])
    elif PurePosixPath(normalized).is_absolute():
        candidate = Path(normalized)
    else:
        candidate = repo / normalized
    return candidate, repo


def _relative_paths(path: str, root: Path) -> tuple[str, str]:
    candidate, repo = _candidate(path, root)
    try:
        lexical = candidate.relative_to(repo)
    except ValueError as exc:
        raise ValueError(f"路径超出仓库根目录：{path}") from exc
    resolved = candidate.resolve(strict=False)
    try:
        canonical = resolved.relative_to(repo)
    except ValueError as exc:
        raise ValueError(f"路径超出仓库根目录：{path}") from exc
    return lexical.as_posix().casefold(), canonical.as_posix().casefold()


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _protected_match(path: str) -> tuple[str, str] | None:
    for protected_root in PROTECTED_ROOTS:
        if _under(path, protected_root):
            return protected_root, "directory"
    if path in PROTECTED_FILES:
        return path, "file"
    parts = PurePosixPath(path).parts
    if parts and parts[0] == "scripts":
        for name in parts[1:]:
            if (
                name.startswith("self_update_")
                or name in {"self_update", "self_update.py", "install_nightly_task.ps1"}
            ):
                return f"scripts/{name}", "file"
    if any(part == ".env" or part.startswith(".env.") for part in parts):
        return next(part for part in parts if part == ".env" or part.startswith(".env.")), "file"
    if ".keys" in parts:
        return ".keys", "directory"
    return None


def resolve_repo_path(path: str, root: str | Path) -> Path:
    candidate, repo = _candidate(path, Path(root))
    try:
        candidate.relative_to(repo)
    except ValueError as exc:
        raise ValueError(f"路径超出仓库根目录：{path}") from exc
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(repo)
    except ValueError as exc:
        raise ValueError(f"路径超出仓库根目录：{path}") from exc
    return resolved


def check_paths(
    paths: Iterable[str], root: str | Path,
    *, allowed_roots: Iterable[str] = ALLOWED_ROOTS,
) -> PolicyDecision:
    repo = Path(root).resolve()
    allowed: list[str] = []
    for root_name in allowed_roots:
        normalized = _normalized_path(root_name).strip("/").casefold()
        if not normalized:
            raise ValueError("白名单根路径不能为空")
        allowed.append(normalized)
    allowed_tuple = tuple(allowed)
    for path in paths:
        try:
            lexical, canonical = _relative_paths(path, repo)
        except ValueError as exc:
            return PolicyDecision(False, str(exc))
        for candidate in (lexical, canonical):
            protected = _protected_match(candidate)
            if protected is not None:
                name, kind = protected
                return PolicyDecision(False, f"命中保护区 {kind}：{name}（{path}）")
        for candidate in (lexical, canonical):
            if not any(_under(candidate, prefix) for prefix in allowed_tuple):
                return PolicyDecision(False, f"路径不在白名单：{path}")
    return PolicyDecision(True)


def validate_patch_paths(
    paths: Iterable[str], root: str | Path,
    *, allowed_roots: Iterable[str] = ALLOWED_ROOTS,
) -> None:
    decision = check_paths(paths, root, allowed_roots=allowed_roots)
    if not decision.allowed:
        raise PermissionError(decision.reason)


def _unquote_path(value: str) -> str:
    value = value.strip()
    if not value.startswith('"'):
        return value
    try:
        unquoted = ast.literal_eval(value)
    except (SyntaxError, ValueError) as exc:
        raise ValueError(f"无法解析补丁路径：{value}") from exc
    if not isinstance(unquoted, str):
        raise ValueError(f"无法解析补丁路径：{value}")
    try:
        return unquoted.encode("latin-1").decode("utf-8")
    except UnicodeEncodeError:
        return unquoted
    except UnicodeDecodeError as exc:
        raise ValueError("补丁路径不是有效 UTF-8") from exc


def _reject_absolute_patch_path(value: str) -> str:
    if PurePosixPath(value).is_absolute() or PureWindowsPath(value).drive:
        raise ValueError("补丁路径必须相对于仓库根目录")
    return value


def _strip_git_prefix(value: str) -> str | None:
    value = _unquote_path(value)
    if value == "/dev/null":
        return None
    value = _reject_absolute_patch_path(value)
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return value


def patch_for_worktree(diff: str, root: Path, *, reverse: bool = False) -> bytes:
    """Encode a validated patch with hunk line endings matching its preimage."""
    lines = diff.replace("\r\n", "\n").rstrip("\n").split("\n")
    preimage_marker = "+++ " if reverse else "--- "
    crlf = in_hunk = False
    for index, line in enumerate(lines):
        if line.startswith("diff --git "):
            crlf = in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        elif not in_hunk and line.startswith(preimage_marker):
            relative = _strip_git_prefix(line[4:].split("\t", 1)[0])
            path = resolve_repo_path(relative, root) if relative is not None else None
            if path is not None and path.is_file():
                content = path.read_bytes()
                crlf = b"\r\n" in content and b"\n" not in content.replace(b"\r\n", b"")
        elif in_hunk and crlf and line[:1] in (" ", "+", "-"):
            no_newline = index + 1 < len(lines) and lines[index + 1].startswith("\\ No newline")
            if not no_newline:
                lines[index] += "\r"
    return ("\n".join(lines) + "\n").encode("utf-8")


def _parse_patch(
    diff: str,
) -> tuple[ChangeMetrics, list[str], list[tuple[str, str]], str | None]:
    def rejected(reason: str) -> tuple[
        ChangeMetrics, list[str], list[tuple[str, str]], str
    ]:
        return ChangeMetrics(0, 0, 0), [], [], reason

    if not isinstance(diff, str) or not diff.strip():
        return rejected("补丁为空")

    lines = diff.splitlines()
    paths: set[str] = set()
    additions: list[tuple[str, str]] = []
    sections = 0
    saw_hunk = False
    index = 0

    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if not line.startswith("diff --git ") or not line[len("diff --git "):].strip():
            return rejected("补丁不是统一 diff 格式")
        sections += 1
        markers: list[str] = []
        current_path = ""
        section_saw_hunk = False
        index += 1

        while index < len(lines):
            line = lines[index]
            if line.startswith("diff --git "):
                break
            if not line.strip():
                index += 1
                continue
            if line == "GIT binary patch" or line.startswith("Binary files "):
                return rejected("补丁不得包含二进制变更")
            if line.startswith("@@"):
                if len(markers) != 2:
                    return rejected("补丁文件段缺少 ---/+++ 标记")
                match = re.match(
                    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line,
                )
                if match is None:
                    return rejected("无效的 diff hunk 头")
                old_remaining = int(match.group(2) or "1")
                new_remaining = int(match.group(4) or "1")
                index += 1
                while old_remaining or new_remaining:
                    if index >= len(lines):
                        return rejected("diff hunk 行数与声明不一致")
                    hunk_line = lines[index]
                    if hunk_line.startswith("\\ No newline at end of file"):
                        index += 1
                        continue
                    prefix = hunk_line[:1]
                    if prefix == " ":
                        old_remaining -= 1
                        new_remaining -= 1
                    elif prefix == "-":
                        old_remaining -= 1
                    elif prefix == "+":
                        new_remaining -= 1
                        if current_path:
                            additions.append((current_path, hunk_line[1:]))
                    else:
                        return rejected("diff hunk 行数与声明不一致")
                    if old_remaining < 0 or new_remaining < 0:
                        return rejected("diff hunk 行数与声明不一致")
                    index += 1
                while index < len(lines) and lines[index].startswith(
                    "\\ No newline at end of file"
                ):
                    index += 1
                saw_hunk = True
                section_saw_hunk = True
                continue
            if section_saw_hunk:
                return rejected("diff hunk 结束后存在额外文件段或内容")
            if line.startswith("--- "):
                if markers:
                    return rejected("补丁文件段包含重复的 --- 标记")
                try:
                    value = _strip_git_prefix(line[4:].split("\t", 1)[0])
                except ValueError as exc:
                    return rejected(str(exc))
                markers.append("old")
                if value is not None:
                    paths.add(value)
            elif line.startswith("+++ "):
                if markers != ["old"]:
                    return rejected("补丁文件段缺少 --- 标记或包含重复的 +++ 标记")
                try:
                    value = _strip_git_prefix(line[4:].split("\t", 1)[0])
                except ValueError as exc:
                    return rejected(str(exc))
                markers.append("new")
                current_path = value or ""
                if value is not None:
                    paths.add(value)
            elif line.startswith("new file mode "):
                if line != "new file mode 100644":
                    return rejected(f"补丁包含不允许的文件模式：{line}")
            elif line.startswith("deleted file mode "):
                if line != "deleted file mode 100644":
                    return rejected(f"补丁包含不允许的文件模式：{line}")
            elif line.startswith(("old mode ", "new mode ")):
                return rejected("补丁不得修改文件模式")
            elif line.startswith((
                "rename from ", "rename to ", "copy from ", "copy to ",
            )):
                try:
                    value = _reject_absolute_patch_path(_unquote_path(line.split(" ", 2)[2]))
                except ValueError as exc:
                    return rejected(str(exc))
                if value != "/dev/null":
                    paths.add(value)
            elif not line.startswith((
                "index ", "similarity index ", "dissimilarity index ",
            )):
                return rejected(f"无法识别的补丁文件段内容：{line[:80]}")
            index += 1

        if len(markers) != 2:
            return rejected("补丁文件段缺少 ---/+++ 标记")

    if sections == 0:
        return rejected("补丁不是统一 diff 格式")
    if not saw_hunk:
        return rejected("补丁没有可应用的内容变更")
    if not paths:
        return rejected("补丁未声明文件")

    try:
        completed = subprocess.run(
            [
                "git", "apply", "--numstat", "--summary", "-z",
                "--unsafe-paths", "--whitespace=nowarn", "-",
            ],
            input=diff if diff.endswith("\n") else diff + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return rejected(f"无法调用 git 解析补丁：{exc}")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()[-500:]
        return rejected(f"git 无法解析补丁：{detail}")

    if "\x00" in completed.stdout:
        chunks = completed.stdout.split("\x00")
        summary = chunks.pop()
        records = chunks
    else:
        records = []
        summary = completed.stdout
    added = deleted = 0
    for record in records:
        fields = record.split("\t", 2)
        if len(fields) != 3:
            return rejected("git 返回了无效的补丁统计")
        added_text, deleted_text, path = fields
        if not added_text.isdigit() or not deleted_text.isdigit():
            return rejected("补丁不得包含二进制变更")
        added += int(added_text)
        deleted += int(deleted_text)
        if path:
            try:
                paths.add(_reject_absolute_patch_path(path))
            except ValueError as exc:
                return rejected(str(exc))
    if not records:
        return rejected("git 未识别到补丁文件")
    for summary_line in summary.splitlines():
        if summary_line.startswith((" create mode ", " delete mode ")):
            mode = summary_line.split()[2]
            if mode != "100644":
                return rejected(f"补丁包含不允许的文件模式：{mode}")
        elif summary_line.startswith(" mode change "):
            return rejected("补丁不得修改文件模式")

    return ChangeMetrics(len(paths), added, deleted), sorted(paths), additions, None


def parse_change_metrics(diff: str) -> ChangeMetrics:
    metrics, _, _, error = _parse_patch(diff)
    if error is not None:
        raise ValueError(error)
    return metrics


def changed_files(diff: str) -> list[str]:
    _, paths, _, error = _parse_patch(diff)
    if error is not None:
        raise ValueError(error)
    return paths


def patch_added_lines(diff: str) -> list[tuple[str, str]]:
    _, _, additions, error = _parse_patch(diff)
    if error is not None:
        raise ValueError(error)
    return additions


def validate_change_metrics(
    metrics: ChangeMetrics, *, max_files: int = DEFAULT_MAX_FILES,
    max_net_lines: int = DEFAULT_MAX_NET_LINES,
) -> PolicyDecision:
    if metrics.files > max_files:
        return PolicyDecision(False, f"改动文件数 {metrics.files} 超过上限 {max_files}")
    if abs(metrics.net_lines) > max_net_lines:
        return PolicyDecision(False, f"净变更 {metrics.net_lines} 行超过上限 ±{max_net_lines}")
    return PolicyDecision(True)


def validate_patch(
    diff: str, root: str | Path, *, max_files: int = DEFAULT_MAX_FILES,
    max_net_lines: int = DEFAULT_MAX_NET_LINES,
) -> PolicyDecision:
    metrics, paths, _, error = _parse_patch(diff)
    if error is not None:
        return PolicyDecision(False, error)
    path_decision = check_paths(paths, root)
    if not path_decision.allowed:
        return path_decision
    return validate_change_metrics(metrics, max_files=max_files, max_net_lines=max_net_lines)


def is_path_allowed(path: str, root: str | Path) -> bool:
    return check_paths([path], root).allowed
