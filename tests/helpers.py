"""测试辅助：为每个用例构建完全隔离的临时系统。

使用临时目录，避免污染 data/ 下的真实运行数据；
强制 offline=True，使模型层稳定走 mock 适配器。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from config.settings import Settings
from core.system_coordinator import SystemCoordinator


def make_settings(root: Path) -> Settings:
    return Settings(
        data_dir=root / "data",
        logs_dir=root / "logs",
        db_path=root / "data" / "test.db",
        key_dir=root / "data" / ".keys",
        model_api_key="",
        offline=True,
        allow_mock_fallback=True,
        blackbox_encrypt=True,
        default_sleep_minutes=10,
    )


class SystemHarness:
    """启动一个隔离的完整系统，测试结束后关闭并清理。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.settings = make_settings(self.root)
        self.settings.ensure_dirs()
        self.system = SystemCoordinator(self.settings)
        self.system.startup()
        self.elysia = self.system.elysia

    @property
    def db(self):
        return self.system.db

    def close(self) -> None:
        try:
            self.system.shutdown()
        finally:
            self._tmp.cleanup()

    def write_memory(
        self,
        content: str,
        *,
        mem_type: str = "user",
        source_type: str = "USER_PROVIDED",
        privacy_level: str = "normal",
        protection_level: str = "normal",
    ):
        from memory.memory_types import MemoryCandidate

        return self.system.memory.write(
            MemoryCandidate(
                content=content,
                mem_type=mem_type,
                source_type=source_type,
                summary=content,
                privacy_level=privacy_level,
                protection_level=protection_level,
            )
        )
