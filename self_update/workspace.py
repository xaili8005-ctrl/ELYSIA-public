"""Isolated code copies for self-update patch generation."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

_IGNORED_NAMES = {
    ".git", ".keys", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".dart_tool", "node_modules", "__pycache__", "build", "dist",
    "data", "logs",
}


class WorkspaceError(RuntimeError):
    pass


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", errors="surrogateescape", check=False, timeout=30,
    )


class CodeWorkspace:
    def __init__(
        self,
        *,
        path: Path,
        repo_root: Path,
        temp_dir: Path,
        mode: str,
        git_runner: Callable[[list[str], Path], subprocess.CompletedProcess[str]],
    ) -> None:
        self.path = path
        self.repo_root = repo_root
        self.temp_dir = temp_dir
        self.mode = mode
        self.branch_or_dir = str(path)
        self._git_runner = git_runner
        self._closed = False

    def __enter__(self) -> "CodeWorkspace":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.mode == "git-worktree":
            try:
                self._git_runner(
                    ["worktree", "remove", "--force", str(self.path)],
                    self.repo_root,
                )
                self._git_runner(["worktree", "prune"], self.repo_root)
            except (OSError, subprocess.SubprocessError):
                pass
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class WorkspaceManager:
    def __init__(
        self,
        repo_root: str | Path,
        *,
        git_runner: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self._git_runner = git_runner or _run_git

    def _copy_ignore(self, directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if name in _IGNORED_NAMES or name == ".env" or name.startswith(".env."):
                ignored.add(name)
                continue
            candidate = Path(directory) / name
            if not candidate.is_symlink():
                continue
            try:
                candidate.resolve(strict=False).relative_to(self.repo_root)
            except (OSError, ValueError):
                ignored.add(name)
        return ignored

    def _remove_partial_worktree(self, path: Path) -> None:
        try:
            self._git_runner(
                ["worktree", "remove", "--force", str(path)], self.repo_root
            )
            self._git_runner(["worktree", "prune"], self.repo_root)
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(path, ignore_errors=True)

    def _align_checkout_line_endings(self, workspace: Path) -> None:
        tracked = self._git_runner(["ls-files", "--eol", "-z"], workspace)
        if tracked.returncode != 0:
            raise WorkspaceError("无法读取隔离工作区的受跟踪文件")
        for record in tracked.stdout.split("\0"):
            info, _, relative = record.partition("\t")
            if not any(kind in info.split() for kind in ("w/lf", "w/crlf", "w/mixed")):
                continue
            target, source = workspace / relative, self.repo_root / relative
            if any(path.resolve() != path or not path.is_file() for path in (target, source)):
                continue
            original, checked_out = source.read_bytes(), target.read_bytes()
            if original != checked_out and original.replace(b"\r\n", b"\n") == checked_out.replace(b"\r\n", b"\n"):
                target.write_bytes(original)

    def cleanup_path(self, path: str | Path) -> None:
        try:
            resolved = Path(path).resolve(strict=False)
            temp_root = Path(tempfile.gettempdir()).resolve()
            relative = resolved.relative_to(temp_root)
        except (OSError, ValueError) as exc:
            raise WorkspaceError("记录的副本路径不在临时目录") from exc
        if (
            len(relative.parts) != 2
            or not relative.parts[0].startswith("elysia-update-")
            or relative.parts[1] != "worktree"
        ):
            raise WorkspaceError("记录的副本路径不是有效更新工作区")
        temp_dir = resolved.parent
        if not temp_dir.exists():
            return
        self._remove_partial_worktree(resolved)
        shutil.rmtree(temp_dir, ignore_errors=True)
        if temp_dir.exists():
            raise WorkspaceError(f"更新副本清理失败：{temp_dir}")

    def create(self) -> CodeWorkspace:
        if not self.repo_root.is_dir():
            raise WorkspaceError(f"仓库目录不存在：{self.repo_root}")
        temp_dir = Path(tempfile.mkdtemp(prefix="elysia-update-"))
        workspace_path = temp_dir / "worktree"
        mode = "directory-copy"
        try:
            try:
                root_check = self._git_runner(
                    ["rev-parse", "--show-toplevel"], self.repo_root
                )
                if root_check.returncode == 0:
                    added = self._git_runner(
                        ["worktree", "add", "--detach", str(workspace_path), "HEAD"],
                        self.repo_root,
                    )
                    if added.returncode == 0 and workspace_path.is_dir():
                        mode = "git-worktree"
                    else:
                        self._remove_partial_worktree(workspace_path)
            except (OSError, subprocess.SubprocessError):
                pass
            if mode == "git-worktree":
                self._align_checkout_line_endings(workspace_path)
            else:
                shutil.copytree(
                    self.repo_root,
                    workspace_path,
                    ignore=self._copy_ignore,
                    symlinks=True,
                )
        except (OSError, subprocess.SubprocessError, WorkspaceError) as exc:
            if mode == "git-worktree":
                self._remove_partial_worktree(workspace_path)
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise WorkspaceError(f"无法创建隔离代码副本：{exc}") from exc
        return CodeWorkspace(
            path=workspace_path,
            repo_root=self.repo_root,
            temp_dir=temp_dir,
            mode=mode,
            git_runner=self._git_runner,
        )
