"""生命周期管理：启动、运行、停止。"""
from __future__ import annotations

import logging
from typing import Any

from core.system_coordinator import SystemCoordinator


class LifecycleManager:
    def __init__(self, coordinator: SystemCoordinator) -> None:
        self.coordinator = coordinator
        self.logger = logging.getLogger("elysia.lifecycle")

    def start(self) -> dict[str, Any]:
        self.logger.info("启动爱莉希雅主体系统")
        result = self.coordinator.startup()
        self.logger.info("主体完整性：%s", result["ais"]["ok"])
        return result

    def stop(self) -> None:
        self.logger.info("停止主体系统")
        self.coordinator.shutdown()

    def __enter__(self) -> "LifecycleManager":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()
