"""心跳：让主体在没有人说话时也按节拍运转（常驻调度循环）。

这里只做"拉线"，不新增任何"决定做什么"的逻辑：把早已存在、各自带限流与审计的
能力，按节拍调用起来——

- 记忆衰减：memory.decay_tick()（默认关闭，见 heartbeat_decay_interval_seconds）
- 情绪衰减：emotion.decay_to_now()（默认每 30 分钟，随心跳运行）
- 主动交流：proactive.maybe_speak()（时间段、每日上限、最短间隔、审计仍由
  ProactiveAction 负责；需要同时打开 proactive_enabled 与 proactive_interval_seconds）
- 通知投递：排空 NotificationManager → 事件总线；主动发言会先写入对话历史，
  再发布 proactive.message，由服务层推给在线的前端。

安全约束：睡眠中、重要写入暂停或安全模式时整拍跳过；单个任务出错只记录，不拖垮心跳。
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from core.utils import new_id, now_iso

logger = logging.getLogger("elysia.heartbeat")
AUTONOMY_SAMPLE_SECONDS = 60


class Heartbeat:
    def __init__(
        self,
        system: Any,
        *,
        tick_seconds: float | None = None,
        decay_interval: float | None = None,
        proactive_interval: float | None = None,
        research_interval: float | None = None,
        sleep_interval: float | None = None,
        dream_echo_interval: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        private_connected: Callable[[], bool] | None = None,
    ) -> None:
        settings = system.settings
        self.system = system
        self.autonomy = getattr(system, "autonomy", None)
        self._private_connected = private_connected or (lambda: False)
        self.tick_seconds = max(
            1.0,
            float(settings.heartbeat_tick_seconds if tick_seconds is None else tick_seconds),
        )
        self.decay_interval = float(
            settings.heartbeat_decay_interval_seconds
            if decay_interval is None else decay_interval
        )
        self.emotion_decay_interval = getattr(settings, "heartbeat_emotion_decay_interval_seconds", 0)
        self.proactive_interval = float(
            settings.proactive_interval_seconds
            if proactive_interval is None else proactive_interval
        )
        self.research_interval = float(
            settings.heartbeat_research_interval_seconds
            if research_interval is None else research_interval
        )
        self.sleep_interval = float(
            getattr(settings, "heartbeat_sleep_interval_seconds", 0)
            if sleep_interval is None else sleep_interval
        )
        self.dream_echo_interval = float(
            getattr(settings, "heartbeat_dream_echo_interval_seconds", 0)
            if dream_echo_interval is None else dream_echo_interval
        )
        self._monotonic = monotonic
        start = monotonic()
        self._last_decay = start
        self._last_emotion_decay = start
        self._last_proactive = start
        self._last_research = start
        self._last_sleep_check = start
        self._last_dream_echo_decay = start
        self._last_autonomy_sample = start - AUTONOMY_SAMPLE_SECONDS
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proactive_thread: threading.Thread | None = None
        self._lifecycle_lock = threading.RLock()
        self._tick_lock = threading.RLock()
        self._proactive_message_ids: dict[str, str] = {}
        self.ticks = 0
        self.last_error: str | None = None

    # ---- 生命周期 ------------------------------------------------------

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            # 从启动这一刻起算间隔：重启后不会立刻补跑衰减或主动发言
            now = self._monotonic()
            self._last_decay = now
            self._last_emotion_decay = now
            self._last_proactive = now
            self._last_research = now
            self._last_sleep_check = now
            self._last_dream_echo_decay = now
            self._last_autonomy_sample = now - AUTONOMY_SAMPLE_SECONDS
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="elysia-heartbeat", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        # 使用真实时钟计算等待预算，不能使用测试/调度注入的时钟。
        deadline = time.monotonic() + max(0.0, timeout)
        self._stop.set()
        if not self._lifecycle_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError("心跳停止未完成：生命周期操作仍在运行")
        try:
            self._stop.set()
            thread = self._thread
            if threading.current_thread() in (thread, self._proactive_thread):
                raise RuntimeError("不能在心跳任务内同步停止心跳")
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))
            if thread is not None and thread.is_alive():
                raise TimeoutError("心跳停止未完成：任务仍在运行，不能关闭数据库")
            proactive_thread = self._proactive_thread
            if proactive_thread is not None:
                proactive_thread.join(max(0.0, deadline - time.monotonic()))
                if proactive_thread.is_alive():
                    raise TimeoutError("主动交流尚未结束，不能关闭数据库")
            if not self._tick_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise TimeoutError("心跳停止未完成：任务仍在运行，不能关闭数据库")
            try:
                self._thread = None
                self._proactive_thread = None
            finally:
                self._tick_lock.release()
        finally:
            self._lifecycle_lock.release()

    @property
    def running(self) -> bool:
        with self._lifecycle_lock:
            return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop.wait(self.tick_seconds):
            try:
                self.tick()
            except Exception:  # tick 内部已分任务保护，这里是最后一道兜底
                logger.exception("心跳异常")

    # ---- 单拍 ----------------------------------------------------------

    def tick(self) -> dict[str, Any]:
        """执行一拍并返回这一拍实际做了什么（便于测试与排查）。"""
        if not self._tick_lock.acquire(blocking=False):
            return {"skipped": "tick_in_progress"}
        try:
            if self._stop.is_set():
                return {"skipped": "stopped"}
            self.ticks += 1
            system = self.system
            now = self._monotonic()
            if self.autonomy is not None and now - self._last_autonomy_sample >= AUTONOMY_SAMPLE_SECONDS:
                self._last_autonomy_sample = now
                self._guarded("autonomy_sample", lambda: self.autonomy.sample(self._private_connected()))
            if system.sleep.sleeping:
                adv = self._guarded("sleep_advance", system.sleep.advance_realtime_sleep)
                if isinstance(adv, dict) and adv.get("phase_changes"):
                    self.system.event_bus.publish("sleep.phase_changed", {
                        "phases": adv["phase_changes"],
                        "sleep_state": system.sleep.state,
                    })
                if isinstance(adv, dict) and adv.get("awakened"):
                    self.system.event_bus.publish("sleep.awakened", {
                        "resumed_messages": adv.get("resumed_messages", 0),
                        "summary": adv.get("summary"),
                    })
                else:
                    return {"skipped": "sleeping"}
            state = system.subject.state
            if state.important_writes_paused or state.safe_mode:
                return {"skipped": "writes_paused"}

            done: dict[str, Any] = {}
            if not self._stop.is_set():
                resumed = self._guarded("resume_pending", system.sleep.resume_next_pending)
                if resumed:
                    done["resumed_messages"] = resumed
            if (
                not self._stop.is_set()
                and self.decay_interval > 0
                and now - self._last_decay >= self.decay_interval
            ):
                self._last_decay = now
                done["decay"] = self._guarded("decay", self._decay)
            if (
                not self._stop.is_set()
                and self.emotion_decay_interval > 0
                and now - self._last_emotion_decay >= self.emotion_decay_interval
            ):
                self._last_emotion_decay = now
                done["emotion_decay"] = self._guarded("emotion_decay", system.emotion.decay_to_now)
            if (
                not self._stop.is_set()
                and system.settings.proactive_enabled
                and self.proactive_interval > 0
                and now - self._last_proactive >= self.proactive_interval
                and (self._proactive_thread is None or not self._proactive_thread.is_alive())
            ):
                self._last_proactive = now
                if threading.current_thread() is self._thread:
                    self._proactive_thread = threading.Thread(
                        target=self._guarded, args=("proactive", self._proactive),
                        name="elysia-heartbeat-proactive", daemon=True,
                    )
                    self._proactive_thread.start()
                else:
                    done["proactive"] = self._guarded("proactive", self._proactive)
            if (
                not self._stop.is_set()
                and self.autonomy is None
                and self.research_interval > 0
                and now - self._last_research >= self.research_interval
            ):
                self._last_research = now
                done["research"] = self._guarded("research", self._research)
            if (
                not self._stop.is_set()
                and self.sleep_interval > 0
                and now - self._last_sleep_check >= self.sleep_interval
            ):
                self._last_sleep_check = now
                done["sleep_check"] = self._guarded("sleep_check", self._sleep_check)
            if (
                not self._stop.is_set()
                and self.dream_echo_interval > 0
                and now - self._last_dream_echo_decay >= self.dream_echo_interval
            ):
                elapsed_hours = max(0.0, (now - self._last_dream_echo_decay) / 3600.0)
                self._last_dream_echo_decay = now
                done["dream_echo_decay"] = self._guarded(
                    "dream_echo_decay", lambda h=elapsed_hours: self._dream_echo_decay(h),
                )
            if not self._stop.is_set():
                delivered = self._guarded("deliver", self._deliver)
                if delivered:
                    done["delivered"] = delivered
            return done
        finally:
            self._tick_lock.release()

    # ---- 具体任务 ------------------------------------------------------

    def _decay(self) -> dict[str, Any]:
        with self.system.subject.important_write_guard() as allowed:
            if not allowed or self.system.subject.state.safe_mode or self.system.ais.safe_mode:
                return {"skipped": "writes_paused"}
            result = self.system.ais.decay_memory()
        self.system.event_bus.publish("memory.decay", result)
        return result

    def _proactive(self) -> str | dict | None:
        # 权限闸与审计都在 ProactiveAction 内；通知排空由 _deliver 统一处理
        if self.autonomy is not None:
            if self._private_connected():
                return self.autonomy.propose(self._send_scheduled_proactive)
            return None
        return self.system.proactive.maybe_speak()

    def _send_scheduled_proactive(self, message: str) -> bool:
        state = self.system.subject.state
        if (self._stop.is_set() or self.system.sleep.sleeping or state.safe_mode
                or state.important_writes_paused or not self._private_connected()):
            return False
        message_id = self.system.conversation.record_proactive(message)
        if message_id is None:
            return False
        event = self.system.event_bus.publish("proactive.message", {
            "id": new_id("note"), "content": message, "priority": "proactive",
            "created_at": now_iso(), "message_id": message_id, "conversation_id": "default",
        })
        return event.delivery_ok

    def _sleep_check(self) -> dict[str, Any]:
        result = self.system.elysia.auto_sleep_check()
        if result.get("slept"):
            decision = result.get("decision") or {}
            self.system.event_bus.publish("sleep.started", {
                "session": result.get("session"),
                "reason": decision.get("reason", ""),
                "goodnight_note": decision.get("goodnight_note", ""),
            })
        return result

    def _dream_echo_decay(self, elapsed_hours: float) -> dict[str, Any]:
        result = self.system.elysia.decay_dream_echoes(elapsed_hours)
        self.system.event_bus.publish("dream.echo_decayed", result)
        return result

    def _research(self) -> dict[str, Any]:
        """处理一个公开研究主题：门控（睡眠/压力/预算/并发/审计）都在 research_cycle 内。

        笔记保存后只告诉你"查完了、待审阅"，不转述网页内容，也不声称已成为确认的知识。
        """
        result = self.system.elysia.research_cycle()
        summary = {
            key: result[key] for key in ("decision", "topic", "saved", "reason", "session_id")
            if key in result
        }
        if result.get("decision") == "ADOPTED":
            self.system.event_bus.publish("learning.researched", summary)
            if result.get("saved"):
                self.system.proactive.share(
                    "learning_share",
                    f"我查完「{result.get('topic')}」了，笔记放在待审阅里，你有空的话帮我看看。",
                )
        return summary

    def _requeue_notification(self, note: Any) -> None:
        """保留原通知 ID 回队，便于重试且不改变审计/前端去重标识。"""
        manager = self.system.conversation.notifications
        lock = getattr(manager, "_lock", None)
        pending = getattr(manager, "pending", None)
        if lock is not None and isinstance(pending, list):
            with lock:
                if all(item.notification_id != note.notification_id for item in pending):
                    pending.append(note)
            return
        manager.push(note.content, note.priority)

    def _delivery_failed(self, note: Any, exc: Exception) -> None:
        self._requeue_notification(note)
        self.last_error = f"deliver:{exc}"
        logger.exception("心跳通知投递失败，已回队：%s", note.notification_id)
        try:
            self.system.event_bus.publish(
                "heartbeat.error",
                {"job": "deliver", "notification_id": note.notification_id, "error": str(exc)},
            )
        except Exception:
            pass

    def _deliver(self) -> list[dict[str, Any]]:
        """逐条投递并回队失败项，避免单条异常丢掉同批其余通知。"""
        if self._stop.is_set():
            return []
        delivered: list[dict[str, Any]] = []
        notes = self.system.conversation.notifications.drain()
        for index, note in enumerate(notes):
            if self._stop.is_set():
                for remaining in notes[index:]:
                    self._requeue_notification(remaining)
                break
            payload: dict[str, Any] = {
                "id": note.notification_id,
                "content": note.content,
                "priority": note.priority,
                "created_at": note.created_at,
            }
            try:
                if note.priority == "proactive":
                    message_id = self._proactive_message_ids.get(note.notification_id)
                    if message_id is None:
                        message_id = self.system.conversation.record_proactive(note.content)
                        if message_id is not None:
                            self._proactive_message_ids[note.notification_id] = message_id
                    payload["message_id"] = message_id
                    event = self.system.event_bus.publish("proactive.message", payload)
                    if not event.delivery_ok:
                        raise RuntimeError("主动消息订阅者投递失败")
                else:
                    event = self.system.event_bus.publish("notification", payload)
                    if not event.delivery_ok:
                        raise RuntimeError("通知订阅者投递失败")
            except Exception as exc:
                self._delivery_failed(note, exc)
                continue
            self._proactive_message_ids.pop(note.notification_id, None)
            delivered.append(payload)
        return delivered

    def _guarded(self, job: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception as exc:
            self.last_error = f"{job}: {exc}"
            logger.exception("心跳任务失败：%s", job)
            try:
                self.system.event_bus.publish(
                    "heartbeat.error", {"job": job, "error": str(exc)}
                )
            except Exception:
                pass
            return {"error": str(exc)} if job != "deliver" else []
