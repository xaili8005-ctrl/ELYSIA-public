"""主体状态（说明书 21 节）。

必须区分四个状态字段：
- sleep_state：主体睡眠状态；
- runtime_state：程序运行状态；
- resource_state：计算资源状态；
- connectivity_state：网络连接状态。

技术运行中断不等于主体自主决定改变睡眠状态。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from core.utils import hash_payload, now_iso


class SleepState(str, Enum):
    AWAKE = "AWAKE"
    DROWSY = "DROWSY"
    LIGHT_SLEEP = "LIGHT_SLEEP"
    DEEP_SLEEP = "DEEP_SLEEP"
    DREAM = "DREAM"
    PARTIAL_AWARENESS = "PARTIAL_AWARENESS"
    AWAKENING = "AWAKENING"
    SUDDEN_AWAKENING = "SUDDEN_AWAKENING"


class RuntimeState(str, Enum):
    RUNNING = "RUNNING"
    DEGRADED = "DEGRADED"
    INTERRUPTED = "INTERRUPTED"
    SAFE_MODE = "SAFE_MODE"
    RECOVERING = "RECOVERING"
    STOPPED = "STOPPED"


class ResourceState(str, Enum):
    NORMAL = "NORMAL"
    CONSTRAINED = "CONSTRAINED"
    CRITICAL = "CRITICAL"
    UNKNOWN = "UNKNOWN"


class ConnectivityState(str, Enum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    DEGRADED = "DEGRADED"
    UNKNOWN = "UNKNOWN"


@dataclass
class SubjectState:
    subject_id: str = "elysia"
    sleep_state: str = SleepState.AWAKE.value
    runtime_state: str = RuntimeState.RUNNING.value
    resource_state: str = ResourceState.NORMAL.value
    connectivity_state: str = ConnectivityState.ONLINE.value
    current_emotion: str = "平静"
    personality_version: int = 1
    active_device: str = ""
    important_writes_paused: bool = False
    safe_mode: bool = False
    last_awakening_at: str | None = None
    updated_at: str = field(default_factory=now_iso)

    @property
    def is_sleeping(self) -> bool:
        return self.sleep_state not in {
            SleepState.AWAKE.value,
            SleepState.DROWSY.value,
            SleepState.AWAKENING.value,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "sleep_state": self.sleep_state,
            "runtime_state": self.runtime_state,
            "resource_state": self.resource_state,
            "connectivity_state": self.connectivity_state,
            "current_emotion": self.current_emotion,
            "personality_version": self.personality_version,
            "active_device": self.active_device,
            "important_writes_paused": self.important_writes_paused,
            "safe_mode": self.safe_mode,
            "last_awakening_at": self.last_awakening_at,
            "updated_at": self.updated_at,
        }

    def snapshot_hash(self) -> str:
        return hash_payload(self.to_dict())
