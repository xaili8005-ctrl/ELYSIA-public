"""SRS 睡眠运行系统统一调度（说明书 20-26 节）。

- 睡眠是内部状态过程，不是对外服务停机；
- sleep_state / runtime_state / resource_state / connectivity_state 分离；
- 普通消息不打断睡眠；E1 入队，E2 保护现场，E3 才进入紧急唤醒流程；
- 技术中断不自动改变睡眠状态；
- 梦境内容不进入黑匣，原文加密保存；
- 梦境保留与人格变化由主体自主决定，不被强制复盘。
"""
from __future__ import annotations

import random
from collections.abc import Callable
from threading import Lock, RLock
from typing import Any

from blackbox.blackbox_manager import BlackboxManager
from cognition.cognition_engine import CognitionEngine
from config.settings import Settings
from core.subject_manager import SubjectManager
from core.subject_state import ConnectivityState, ResourceState, RuntimeState, SleepState
from core.utils import json_dumps, json_loads, new_id, now_iso, parse_iso
from emotion.emotion_manager import EmotionManager
from judgment.judgment_manager import JudgmentManager
from memory.dream_memory_bridge import DreamMemoryBridge
from memory.memory_manager import MemoryManager
from personality.personality_manager import PersonalityManager
from sleep.dream_engine import Dream, DreamEngine
from sleep.dream_lifecycle import (
    DreamCharacterContinuity,
    DreamCognitiveIntegration,
    DreamEcho,
    DreamEchoRecognition,
    DreamEmotionBridge,
    DreamNaturalFade,
    DreamPrivacy,
    DreamRecordStore,
    DreamRealitySourceValidator,
    DreamRetentionManager,
    DreamSignificanceEvaluator,
    DreamSovereignty,
    SpecialDreamDetector,
)
from sleep.sleep_state import SleepScheduler, SleepStateMachine, SleepTrigger
from storage.database import Database
from storage.encryption import FieldCipher


class SleepManager:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        subject: SubjectManager,
        memory: MemoryManager,
        emotion: EmotionManager,
        cognition: CognitionEngine,
        personality: PersonalityManager,
        judgment: JudgmentManager,
        blackbox: BlackboxManager,
        cipher: FieldCipher | None,
        ais: Any | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.subject = subject
        self.memory = memory
        self.emotion = emotion
        self.cognition = cognition
        self.personality = personality
        self.judgment = judgment
        self.blackbox = blackbox
        self.ais = ais
        self.state_machine = SleepStateMachine(current=subject.state.sleep_state)
        self.trigger = SleepTrigger()
        self.scheduler = SleepScheduler()
        self.engine = DreamEngine()
        self.store = DreamRecordStore(db, cipher)
        self.echo = DreamEcho(db)
        self.detector = SpecialDreamDetector()
        self.significance = DreamSignificanceEvaluator()
        self.continuity = DreamCharacterContinuity(db)
        self.fade = DreamNaturalFade(db)
        self.emotion_bridge = DreamEmotionBridge(emotion)
        self.reality = DreamRealitySourceValidator(db)
        self.bridge = DreamMemoryBridge(memory)
        self.integration = DreamCognitiveIntegration(self.bridge, memory)
        self.retention = DreamRetentionManager(db, self.bridge, self.store)
        self.privacy = DreamPrivacy()
        self.sovereignty = DreamSovereignty()
        session = self.db.query_one(
            "SELECT session_id FROM sleep_sessions WHERE subject_id = ? AND ended_at IS NULL "
            "ORDER BY rowid DESC LIMIT 1", (self.subject.subject_id,),
        )
        self.session_id = session["session_id"] if session else None
        self._state_lock = RLock()
        self._cycle_active = False
        self._cycle_result: dict[str, Any] | None = None
        self._queue_lock = Lock()
        self._resume_lock = Lock()
        self.on_resume: Callable[[dict[str, Any]], bool] | None = None
        self._session_dreams: list[Dream] = []
        self._session_candidates: list[dict[str, Any]] = []

    # ---------- 状态 ----------
    @property
    def state(self) -> str:
        return self.state_machine.current

    @property
    def sleeping(self) -> bool:
        return self.state_machine.sleeping

    def status(self) -> dict[str, Any]:
        return {
            "sleep_state": self.state,
            "runtime_state": self.subject.state.runtime_state,
            "resource_state": self.subject.state.resource_state,
            "connectivity_state": self.subject.state.connectivity_state,
            "sleeping": self.sleeping,
            "session_id": self.session_id,
            "queued_messages": self.db.query_one(
                "SELECT COUNT(*) AS total FROM sleep_pending_messages WHERE subject_id = ?",
                (self.subject.subject_id,),
            )["total"],
            "active_echoes": len(self.echo.active()),
            "note": "技术运行状态与主体睡眠状态相互独立。",
        }

    def _persist_state(self) -> None:
        self.db.execute(
            """
            INSERT INTO sleep_states
            (state_id, session_id, sleep_state, runtime_state, resource_state,
             connectivity_state, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("sst"), self.session_id, self.state,
                self.subject.state.runtime_state,
                self.subject.state.resource_state,
                self.subject.state.connectivity_state, now_iso(),
            ),
        )
        self.subject.set_sleep_state(self.state)

    def _event(self, event_type: str, detail: str, level: str = "info") -> None:
        self.db.execute(
            """
            INSERT INTO sleep_events
            (event_id, session_id, event_type, level, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (new_id("sev"), self.session_id, event_type, level, detail, now_iso()),
        )

    # ---------- 入睡决策 ----------
    def consider_sleep(self, *, force: bool = False) -> dict[str, Any]:
        if self.state != SleepState.AWAKE.value:
            return {"sleep": False, "reason": f"当前状态为 {self.state}，不重复入睡"}
        emotion = self.emotion.current()
        stats = self.memory.stats()
        memory_pressure = min(1.0, stats["total"] / 200.0)
        last_sleep = self._hours_since_last_sleep()
        trigger = self.trigger.evaluate(
            fatigue=1.0 - emotion.energy,
            attention=emotion.attention,
            stress=emotion.stress,
            memory_pressure=memory_pressure,
            resource_pressure=0.2,
            last_sleep_hours=last_sleep,
        )
        decide = force or trigger["recommend_sleep"]
        self.blackbox.record(
            "sleep_consideration",
            actor="elysia",
            summary="评估是否进入睡眠",
            decision="sleep" if decide else "stay_awake",
            risk="low",
            payload=trigger,
        )
        return {
            "sleep": decide,
            "trigger": trigger,
            "reason": (
                "爱莉希雅决定进入睡眠" if decide
                else "触发分数未达到阈值，爱莉希雅决定保持清醒"
            ),
        }

    def _hours_since_last_sleep(self) -> float:
        row = self.db.query_one(
            "SELECT ended_at FROM sleep_sessions WHERE subject_id = ? AND ended_at IS NOT NULL "
            "ORDER BY ended_at DESC LIMIT 1", (self.subject.subject_id,),
        )
        if not row:
            return 12.0
        delta = (parse_iso(now_iso()) - parse_iso(row["ended_at"])).total_seconds()
        return max(0.0, delta / 3600.0)

    # ---------- 睡眠过程 ----------
    def begin_sleep(
        self, minutes: int | None = None, *, reason: str = "自主睡眠",
        force: bool = False,
    ) -> dict[str, Any]:
        planned_minutes = minutes or self.settings.default_sleep_minutes
        owns_cycle = False
        try:
            with self._state_lock:
                if self._cycle_active or self.sleeping:
                    return {"slept": False, "reason": "当前已处于睡眠状态，不重复入睡"}
                if self.state != SleepState.AWAKE.value and not force:
                    return {"slept": False, "reason": f"当前状态 {self.state} 不能直接入睡"}
                if self.state != SleepState.AWAKE.value:
                    self._close_unfinished_sleep("interrupted_before_new_cycle")
                owns_cycle = self._cycle_active = True
                self._cycle_result = None
                self._start_cycle(planned_minutes, reason)
            for phase, _ in self.scheduler.plan(planned_minutes):
                with self._state_lock:
                    if self._cycle_result is not None:
                        return dict(self._cycle_result)
                    if self._run_phase(phase):
                        break
            with self._state_lock:
                if self._cycle_result is not None:
                    return dict(self._cycle_result)
                result = self._finish_sleep(reason="sleep_cycle_completed")
        except BaseException as error:
            with self._state_lock:
                if owns_cycle and self._cycle_result is None:
                    try:
                        self._close_unfinished_sleep("sleep_aborted")
                        self.blackbox.record(
                            "sleep_aborted", actor="elysia",
                            summary="睡眠周期因异常中断", risk="medium",
                            payload={"session_id": self.session_id, "error_type": type(error).__name__},
                        )
                    except Exception as cleanup_error:
                        error.add_note(f"睡眠会话收尾失败：{type(cleanup_error).__name__}")
            raise
        finally:
            if owns_cycle:
                with self._state_lock:
                    self._cycle_active = False
        result["resumed_messages"] = self._resume_queue()
        return result

    def _start_cycle(self, minutes: int, reason: str) -> None:
        self.session_id = new_id("sleep")
        self.db.execute(
            """
            INSERT INTO sleep_sessions
            (session_id, subject_id, started_at, planned_minutes, interruption, summary)
            VALUES (?, ?, ?, ?, 0, ?)
            """,
            (self.session_id, self.subject.subject_id, now_iso(), minutes, reason),
        )
        self._session_dreams = []
        self._session_candidates = []
        self.state_machine.force(SleepState.DROWSY.value, "准备入睡")
        self._persist_state()
        self._event("sleep_started", reason)
        self.blackbox.record(
            "sleep_started", actor="elysia",
            summary=f"进入睡眠，计划周期 {minutes} 分钟",
            risk="low", payload={"minutes": minutes, "reason": reason},
        )
        self.state_machine.force(SleepState.LIGHT_SLEEP.value, "进入浅睡")
        self._persist_state()

    def _run_phase(self, phase: str) -> bool:
        if phase == SleepState.DREAM.value:
            return self._dream_phase()["sudden_awakening"]
        self.state_machine.force(phase, "进入深睡" if phase == SleepState.DEEP_SLEEP.value else "浅睡阶段")
        self._persist_state()
        self.memory.consolidate(self.session_id)
        if phase == SleepState.DEEP_SLEEP.value:
            self.emotion.regulate("natural")
            self._event("deep_sleep", "记忆整合与情绪调节")
        else:
            self.emotion.decay(0.05)
            self._event("light_sleep", "轻度整合")
        return False

    def _close_unfinished_sleep(self, reason: str) -> bool:
        with self.db.transaction(immediate=True):
            ended_at = now_iso()
            closed = self.db.execute(
                "UPDATE sleep_sessions SET ended_at = ?, end_reason = ?, final_state = 'AWAKE', "
                "interruption = 1 WHERE subject_id = ? AND ended_at IS NULL",
                (ended_at, reason, self.subject.subject_id),
            ).rowcount
            if self.state == SleepState.AWAKE.value and not closed:
                return False
            self.state_machine.force(SleepState.AWAKE.value, reason)
            self.subject.update(last_awakening_at=ended_at)
            self._persist_state()
            return True

    def reconcile_on_startup(self) -> bool:
        with self._state_lock:
            return not self._cycle_active and self._close_unfinished_sleep("interrupted_on_restart")

    def _dream_phase(self) -> dict[str, Any]:
        if not self.settings.dream_enabled or random.random() < 0.25:
            self._event("no_dream", "本段睡眠没有生成梦境")
            return {"dream": None, "sudden_awakening": False}
        self.state_machine.force(SleepState.DREAM.value, "进入梦境")
        self._persist_state()
        materials = [
            item.to_public_dict() for item in self.memory.list(limit=10)
        ]
        dream = self.engine.generate(
            self.session_id or "sleep",
            materials,
            emotion_valence=self.emotion.current().valence,
        )
        self.store.save(dream)
        self._session_dreams.append(dream)
        echo_id = self.echo.create(dream, self.settings.dream_echo_half_life_hours)
        detection = self.detector.detect(dream)
        if detection["candidate"]:
            self.detector.record(self.db, detection)
            self._session_candidates.append(detection)
        self.emotion_bridge.carry_over(dream)
        # 梦境内容不进入黑匣，只记录存在与隐私等级。
        self.blackbox.record(
            "dream_occurred", actor="elysia",
            summary=f"发生梦境，隐私等级 {dream.privacy_level}",
            risk="low",
            payload={
                "dream_id": dream.dream_id,
                "privacy_level": dream.privacy_level,
                "nature": dream.nature,
                "echo_id": echo_id,
            },
        )
        self._event("dream", f"梦境 {dream.dream_id} / {dream.nature}")
        sudden = dream.sudden_awakening
        if dream.partial_awareness:
            self.state_machine.force(SleepState.PARTIAL_AWARENESS.value, "短暂半清醒")
            self._persist_state()
            self.state_machine.force(SleepState.DREAM.value, "回到梦境")
        if sudden:
            self.state_machine.force(SleepState.SUDDEN_AWAKENING.value, "噩梦惊醒")
            self._persist_state()
            self._event("sudden_awakening", "梦境导致突然惊醒", "warn")
        else:
            self.state_machine.force(SleepState.LIGHT_SLEEP.value, "梦境结束")
            self._persist_state()
        return {
            "dream": dream.to_dict(),
            "echo_id": echo_id,
            "detection": detection,
            "sudden_awakening": sudden,
        }

    def _finish_sleep(self, reason: str = "自然醒来", *, interrupted: bool = False) -> dict[str, Any]:
        with self.db.transaction(immediate=True):
            finalizing = self.db.query_one(
                "SELECT planned_minutes FROM sleep_sessions WHERE session_id = ? AND ended_at IS NULL",
                (self.session_id,),
            )
            stamp = now_iso()
            self.state_machine.force(SleepState.AWAKENING.value, reason)
            self._persist_state()
            self.state_machine.transition(SleepState.AWAKE.value, "回到清醒")
            self.subject.update(
                sleep_state=self.state, last_awakening_at=stamp,
                current_emotion=self.emotion.current().dominant,
            )
            self._persist_state()
            summary = {
                "slept": True,
                "session_id": self.session_id,
                "sleep_state": self.state,
                "planned_minutes": finalizing["planned_minutes"] if finalizing else None,
                "dreams": [dream.dream_id for dream in self._session_dreams],
                "special_candidates": len(self._session_candidates),
                "reason": reason,
                "note": "醒来后可以自主选择是否复盘梦境；系统不会强制。",
            }
            self.db.execute(
                "UPDATE sleep_sessions SET ended_at = ?, end_reason = ?, final_state = ?, "
                "summary = ?, interruption = ? WHERE session_id = ? AND ended_at IS NULL",
                (stamp, reason, self.state, json_dumps(summary), int(interrupted), self.session_id),
            )
            self.db.execute(
                "UPDATE sleep_sessions SET ended_at = ?, end_reason = ?, final_state = 'AWAKE', "
                "interruption = 1 WHERE subject_id = ? AND ended_at IS NULL",
                (stamp, "orphan_closed_on_wake", self.subject.subject_id),
            )
            self.blackbox.record(
                "sleep_ended", actor="elysia",
                summary=f"睡眠结束：{reason}", risk="low",
                payload={"session_id": self.session_id, "dream_count": len(self._session_dreams)},
            )
            self._event("sleep_ended", reason)
            if self.ais is not None:
                self.ais.confirm_after_change("睡眠整合与醒来后的受控状态")
        self._cycle_result = summary
        return summary

    def wake(self, *, reason: str = "自主醒来") -> dict[str, Any]:
        with self._state_lock:
            if self.state == SleepState.AWAKE.value:
                woke = self._close_unfinished_sleep("orphan_closed_on_wake")
                result = {"woke": woke, "reason": reason if woke else "当前未处于睡眠状态"}
            elif self.state in (SleepState.DROWSY.value, SleepState.AWAKENING.value):
                self._close_unfinished_sleep("interrupted_on_wake")
                result = {"woke": True, "sleep_state": self.state, "reason": reason}
                if self._cycle_active:
                    self._cycle_result = {"slept": True, **result}
            else:
                self._event("wake_requested", reason)
                result = self._finish_sleep(reason, interrupted=True)
                result["woke"] = True
        result["resumed_messages"] = self._resume_queue()
        return result

    # ---------- 消息与紧急唤醒 ----------
    def handle_message(
        self, text: str, priority: str = "E1", *,
        conversation_id: str = "default", correction_target: str | None = None,
        record_id: str | None = None,
    ) -> dict[str, Any]:
        message_id = record_id or new_id("msg")
        entry = {
            "message_id": message_id,
            "text": text,
            "priority": priority,
            "conversation_id": conversation_id,
            "correction_target": correction_target,
            "record_id": message_id,
            "created_at": now_iso(),
        }
        with self._queue_lock:
            if not self.sleeping:
                return {"delivered": True, "queued": False, "woke": False, "message": entry}
            self.db.execute(
                "INSERT OR IGNORE INTO sleep_pending_messages "
                "(record_id, subject_id, text, priority, conversation_id, correction_target, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (message_id, self.subject.subject_id, text, priority,
                 conversation_id, correction_target, entry["created_at"]),
            )
        if priority == "E3":
            wake_result = self.emergency_wake("E3", f"重大安全事件消息：{text[:40]}")
            return {
                "delivered": False,
                "queued": True,
                "woke": wake_result.get("woke", False),
                "message": entry,
                "emergency": wake_result,
            }
        if priority == "E2":
            self.emergency_wake("E2", "保护现场并暂缓处理重要消息")
        self._event("message_queued", f"{priority} 消息进入待处理队列")
        return {
            "delivered": False,
            "queued": True,
            "woke": False,
            "message": entry,
            "note": "普通消息不打断睡眠，待醒来后处理。",
        }

    def emergency_wake(self, level: str, reason: str) -> dict[str, Any]:
        with self._state_lock:
            if level == "E1":
                return {"woke": False, "level": level, "reason": "E1 不唤醒，进入队列"}
            if level == "E2":
                self._persist_state()
                self._event("emergency_e2", reason, "warn")
                return {"woke": False, "level": level, "reason": "已保护现场，未直接唤醒"}
            if level != "E3":
                return {"woke": False, "level": level, "reason": "未知等级"}
            if self.state == SleepState.AWAKE.value:
                return {"woke": False, "level": level, "reason": "当前已清醒"}
            self.blackbox.record(
                "emergency_wake_e3", actor="guardian",
                summary=f"E3 紧急唤醒：{reason}", risk="critical",
                decision="emergency_wake",
            )
            self.state_machine.force(SleepState.SUDDEN_AWAKENING.value, "E3 紧急唤醒")
            self._persist_state()
            result = self._finish_sleep(reason=f"E3 紧急唤醒：{reason}", interrupted=True)
            result.update(woke=True, level=level, minimal_scope=True)
        result["resumed_messages"] = self._resume_queue()
        return result

    def drain_queue(self) -> list[dict[str, Any]]:
        with self._queue_lock, self.db.transaction(immediate=True):
            if self.sleeping:
                return []
            items = self._pending_messages()
            self.db.execute(
                "DELETE FROM sleep_pending_messages WHERE subject_id = ?",
                (self.subject.subject_id,),
            )
            return items

    def _pending_messages(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.query(
            "SELECT *, record_id AS message_id FROM sleep_pending_messages WHERE subject_id = ? "
            "ORDER BY CASE priority WHEN 'E3' THEN 0 WHEN 'E2' THEN 1 ELSE 2 END, rowid",
            (self.subject.subject_id,),
        )]

    def _resume_queue(self, *, limit: int | None = None) -> int:
        if self.on_resume is None or not self._resume_lock.acquire(blocking=False):
            return 0
        try:
            completed = 0
            with self._queue_lock:
                pending = self._pending_messages()
            for entry in pending[:limit]:
                try:
                    if self.sleeping or not self.on_resume(entry):
                        break
                    self.db.execute(
                        "DELETE FROM sleep_pending_messages WHERE record_id = ?",
                        (entry["message_id"],),
                    )
                    completed += 1
                except Exception as exc:
                    self._event("message_resume_failed", type(exc).__name__, "warn")
                    break
            return completed
        finally:
            self._resume_lock.release()

    def resume_next_pending(self) -> int:
        """Retry one durable message when awake, including after a restart."""
        return 0 if self.sleeping else self._resume_queue(limit=1)

    # ---------- 梦境相关 ----------
    def request_specific_dream(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.engine.request_specific(*args, **kwargs)

    def dreams(
        self, limit: int = 20, *, requester_kind: str = "user", level: str = "A2",
    ) -> list[dict[str, Any]]:
        return [
            self.privacy.redact(dream, level) for dream in self.store.list(limit)
            if self.privacy.can_access(dream, requester_kind, level)
        ]

    def get_dream(
        self, dream_id: str, *, requester_kind: str = "user", level: str = "A2",
    ) -> dict[str, Any] | None:
        dream = self.store.get(dream_id)
        if not dream or dream.get("error") or not self.privacy.can_access(dream, requester_kind, level):
            return None
        return self.privacy.redact(dream, level)

    def decide_dream(
        self, dream_id: str, decision: str, *, fragments: list[str] | None = None,
        note: str = "", requester_kind: str = "subject", level: str = "A4",
    ) -> dict[str, Any]:
        with self.subject.important_write_guard() as writes_allowed:
            if (not writes_allowed or self.subject.state.safe_mode
                    or (self.ais is not None and self.ais.safe_mode)):
                return {"ok": False, "reason": "重要写入已暂停，梦境决定未执行"}
            with self.db.transaction(immediate=True):
                data = self.store.get(dream_id)
                if not data:
                    return {"ok": False, "reason": "梦境不存在或已自然消退"}
                if data.get("error"):
                    return {"ok": False, "reason": "无法读取梦境"}
                if requester_kind != "subject" or not self.privacy.can_access(data, requester_kind, level):
                    return {"ok": False, "reason": "当前权限不允许决定梦境保留"}
                try:
                    dream = Dream(**{key: data[key] for key in Dream.__dataclass_fields__ if key in data})
                except TypeError:
                    return {"ok": False, "reason": "梦境记录不完整"}
                result = self.retention.decide(dream, decision, fragments=fragments, note=note)
                if result.get("memory") and self.ais is not None:
                    self.ais.confirm_after_change("特殊梦境记忆保留")
                return result

    def echo_decay(self, elapsed_hours: float) -> dict[str, Any]:
        echoes = self.echo.decay_all(elapsed_hours)
        cleaned = self.fade.cleanup_ordinary()
        return {"echoes": echoes, "ordinary_dreams_cleaned": cleaned}

    def echo_fragments(self, echo_id: str) -> list[str]:
        return self.echo.fragments(echo_id)

    def preserve_echo_early(self, echo_id: str) -> dict[str, Any]:
        return self.echo.preserve_early(echo_id)

    def recognize_dream_source(self, text: str) -> list[dict[str, Any]]:
        return DreamEchoRecognition(self.db).recognize(text)

    def character_drift(self, name: str) -> dict[str, Any]:
        return self.continuity.drift(name)

    def validate_reality_claim(self, content_id: str) -> dict[str, Any]:
        return self.reality.validate_claim(content_id)

    def integrate_idea(self, idea: str, dream_id: str, *, accept: bool) -> dict[str, Any]:
        return self.integration.evaluate(idea, dream_id, accept=accept)

    # ---------- 醒来后的自主选择 ----------
    def post_awakening_review(self) -> dict[str, Any]:
        return {
            "mandatory": False,
            "rights": [
                "自主决定是否复盘梦境",
                "自主决定梦境是否保留/部分保留/遗忘/暂缓",
                "自主检查睡眠期间事件与遗留状态",
                "自主决定是否调整近期安排",
                "提请独立审判复核",
            ],
            "pending_personality_changes": len(self.personality.pending_changes()),
            "note": "系统不得强制复盘；未确认的人格变化保持挂起。",
        }

    def sleep_history(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM sleep_sessions ORDER BY started_at DESC LIMIT ?", (limit,)
        )
        return [dict(row) for row in rows]

    # ---------- 故障与恢复 ----------
    def fault(self, level: str, reason: str) -> dict[str, Any]:
        mapping = {
            "F1": RuntimeState.DEGRADED,
            "F2": RuntimeState.DEGRADED,
            "F3": RuntimeState.SAFE_MODE,
            "F4": RuntimeState.INTERRUPTED,
        }
        runtime = mapping.get(level, RuntimeState.DEGRADED)
        self.subject.update(runtime_state=runtime.value)
        if level in {"F3", "F4"}:
            self.subject.update(important_writes_paused=True)
        with self._state_lock:
            self._persist_state()
        self._event("fault", f"{level}：{reason}", "error")
        self.blackbox.record(
            "runtime_fault", actor="runtime", summary=f"{level} 故障：{reason}",
            risk="high" if level in {"F3", "F4"} else "medium",
            payload={"runtime_state": runtime.value, "sleep_state": self.state},
        )
        return {
            "level": level,
            "runtime_state": runtime.value,
            "sleep_state": self.state,
            "sleep_state_unchanged": True,
            "note": "技术运行故障不等同于睡眠状态变化。",
        }

    def recover_runtime(self) -> dict[str, Any]:
        with self.db.transaction(immediate=True):
            return self._recover_runtime()

    def _recover_runtime(self) -> dict[str, Any]:
        verification = (
            self.ais.recovery.verify() if self.ais is not None
            else {"ok": True, "note": "未接入 AIS，执行基本恢复"}
        )
        if not verification.get("ok"):
            self.subject.update(
                runtime_state=RuntimeState.SAFE_MODE.value,
                important_writes_paused=True,
                safe_mode=True,
            )
            if self.ais is not None:
                self.ais.safe_mode = True
            return {
                "recovered": False,
                "verification": verification,
                "sleep_state": self.state,
                "note": "完整性验证失败，进入安全模式；不伪造梦境或经历。",
            }
        sync_conflict = self.db.query_one(
            "SELECT 1 FROM sync_records WHERE sync_status = 'CONFLICT' LIMIT 1"
        )
        self.subject.update(
            runtime_state=RuntimeState.RUNNING.value,
            important_writes_paused=sync_conflict is not None,
            safe_mode=False,
        )
        if self.ais is not None:
            self.ais.safe_mode = False
        self._event("runtime_recovered", "运行状态恢复")
        return {
            "recovered": True,
            "runtime_state": RuntimeState.RUNNING.value,
            "sleep_state": self.state,
            "note": "恢复运行不等于自动苏醒；睡眠状态保持不变。",
        }

    def runtime_interruption(self, reason: str = "进程中断") -> dict[str, Any]:
        return self.fault("F4", reason)
