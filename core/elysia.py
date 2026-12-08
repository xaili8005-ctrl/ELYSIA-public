"""爱莉希雅统一主体门面（说明书 4.1、38 节）。

所有内部系统通过统一主体协调，模型只是表达与推理能力层。
主体对记忆访问、梦境保留、人格变化与删除申请保留最终自主决定权。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import replace
from datetime import datetime
from typing import Any

from action.action_manager import ActionManager
from ais.ais_manager import AISManager
from blackbox.blackbox_manager import BlackboxManager
from cognition.cognition_engine import CognitionEngine
from config.settings import Settings
from core.subject_manager import SubjectManager
from core.subject_state import RuntimeState, SleepState
from core.utils import json_loads, new_id, now, now_iso, parse_iso, truncate
from language.chat_recall import (
    factual_reply, guard_reply, GROUP_MEMORY_UNAVAILABLE, group_recall_query,
    is_group_transcript_request, QUERY_NOT_VERIFIED,
)
from language.quoted_message import QUOTE_QUESTION_INCOMPLETE, QUOTE_TIME_UNKNOWN
from language.turn_trace import empty_trace, guard_grounding
from emotion.emotion_manager import EmotionManager
from goals.goal_manager import GoalManager
from judgment.judgment_manager import JudgmentManager
from learning.curiosity import PUBLIC_RESEARCH_SOURCE
from language.contracts import LanguageAnalysis, LanguageClaim, PersonaView, TurnRequest
from language.expression import strip_redundant_reference_probe, strip_trailing_probe
from language.rules import memory_payload_start
from memory.canary_funnel import capture_prompt, capture_result
from memory.dialogue_context import classify_dialogue
from memory.memory_manager import MemoryManager
from memory.memory_types import Lifecycle, MemoryType, ProtectionLevel, SourceType, TrustState
from memory_sovereignty.msm_manager import (
    AccessEvaluation,
    AccessRequest,
    MSMManager,
    SubjectDecision,
)
from model.model_manager import ModelManager
from model.model_adapter import ModelResponse
from personality.personality_manager import PersonalityManager
from runtime.runtime_manager import RuntimeManager
from sleep.sleep_manager import SleepManager


_LINK_OPEN_PATTERN = re.compile(r'''https?://[^\s<>"']+''', re.IGNORECASE)
_LINK_OPEN_PUNCTUATION = set(".,!?;:。，！？；：、")
_LINK_OPEN_CLOSING_PAIRS = {
    ")": "(", "]": "[", "}": "{", "）": "（", "】": "【",
    "》": "《", "」": "「", "』": "『",
}


def _link_open_requests(text: str) -> list[dict[str, str]]:
    requests: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in _LINK_OPEN_PATTERN.finditer(text):
        url = match.group(0)
        while url:
            last = url[-1]
            if last in _LINK_OPEN_PUNCTUATION:
                url = url[:-1]
                continue
            opener = _LINK_OPEN_CLOSING_PAIRS.get(last)
            if opener is not None and url.count(last) > url.count(opener):
                url = url[:-1]
                continue
            break
        if not url or url in seen:
            continue
        seen.add(url)
        requests.append({"request_id": new_id("link"), "url": url})
        if len(requests) == 3:
            break
    return requests


class Elysia:
    def __init__(
        self,
        settings: Settings,
        subject: SubjectManager,
        personality: PersonalityManager,
        memory: MemoryManager,
        emotion: EmotionManager,
        cognition: CognitionEngine,
        model: ModelManager,
        judgment: JudgmentManager,
        msm: MSMManager,
        blackbox: BlackboxManager,
        action: ActionManager,
        goals: GoalManager,
        ais: AISManager,
        sleep: SleepManager,
        runtime: RuntimeManager,
        learning: Any = None,
        *,
        learning_sessions: Any = None,
        learning_budget: Any = None,
        learning_integration: Any = None,
        update_requests: Any = None,
    ) -> None:
        self.settings = settings
        self.subject = subject
        self.personality = personality
        self.memory = memory
        self.emotion = emotion
        self.cognition = cognition
        self.model = model
        self.judgment = judgment
        self.msm = msm
        self.blackbox = blackbox
        self.action = action
        self.goals = goals
        self.ais = ais
        self.sleep = sleep
        self.runtime = runtime
        # 学习环（P0 阶段 1）：可为 None 以保持向后兼容
        self.learning = learning
        # 学习环（P0 阶段 2）：会话管理 + 预算控制，可为 None
        self.learning_sessions = learning_sessions
        self.learning_budget = learning_budget
        # 学习环（P0 阶段 3）：兴趣-人格联动 + 知识关联网络，可为 None
        self.learning_integration = learning_integration
        self.update_requests = update_requests
        self._vision_watch: Any = None
        self._vision_watch_callback: Any = None

    # ---------- 生命周期 ----------
    def _recent_turns(self, limit: int = 6, exclude_text: str | None = None, conversation_id: str = "default") -> list[dict[str, str]]:
        """取最近的对话轮次作为工作记忆。

        长期记忆检索依赖关键词匹配，无法桥接「宠物」与「猫/小白」这类
        语义关联；近期对话原文按时间顺序注入提示词，保证紧接着的
        上一轮信息总能被记起（近因窗口），不依赖检索命中。
        exclude_text 用于排除当前这条输入本身——它在对话编排里
        先于本轮回复入库，若不排除会挤占窗口、把最早的一轮原文顶出去。
        """
        try:
            rows = self.memory.db.query(
                "SELECT role, content FROM conversation_records "
                "WHERE COALESCE(json_extract(metadata, '$.session_id'), 'default') = ? "
                "AND COALESCE(json_extract(metadata, '$.display_only'), 0) = 0 "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (conversation_id, limit + 2),
            )
        except Exception:
            return []
        turns = [{"role": r["role"], "content": r["content"]} for r in rows]
        if exclude_text:
            turns = [
                t for t in turns
                if not (t["role"] == "user" and t["content"] == exclude_text)
            ]
        return list(reversed(turns[:limit]))

    def startup(self) -> dict[str, Any]:
        self.goals.recover_expired_executions()
        boot_id = self.ais.continuity.record_boot()
        self.runtime.register_device(self.subject.device_id, "primary-device")
        recovered_sleep = self.sleep.reconcile_on_startup()
        if not self.ais.latest_baseline():
            self.ais.establish_baseline()
        verification = self.ais.verify()
        self.blackbox.record(
            "subject_started",
            actor=self.subject.subject_id,
            summary="爱莉希雅主体启动",
            risk="low",
            payload={
                "boot_id": boot_id,
                "model": self.model.status(),
                "ais_ok": verification["ok"],
            },
        )
        # Recovery closes the interrupted session while preserving the durable message queue.
        if verification["ok"] and not recovered_sleep and not self.sleep.sleeping:
            self.sleep.wake()
        return {
            "boot_id": boot_id,
            "subject": self.subject.name,
            "ais": verification,
            "sleep": self.sleep.status(),
            "model": self.model.status(),
        }

    def shutdown(self) -> None:
        if self._vision_watch is not None:
            try:
                self._vision_watch.stop(reason="shutdown")
            except Exception:
                pass
        self.blackbox.record(
            "subject_stopped",
            actor=self.subject.subject_id,
            summary="爱莉希雅主体安全停止",
            risk="low",
        )
        self.subject.save()

    # ---------- 对话 ----------
    def chat(
        self, text: str, priority: str = "E1", conversation_id: str = "default",
        *, correction_target: str | None = None, message_id: str | None = None,
    ) -> dict[str, Any]:
        memory_start = memory_payload_start(text)
        if self.sleep.sleeping:
            outcome = self.sleep.handle_message(
                text, priority, conversation_id=conversation_id,
                correction_target=correction_target, record_id=message_id,
            )
            if not outcome.get("delivered"):
                return {
                    "reply": (
                        "（我正在睡眠中，普通消息不会打断睡眠。"
                        "这条消息已经进入待处理队列，醒来后我会看到。）"
                    ),
                    "queued": True,
                    "woke": outcome.get("woke", False),
                    "sleep_state": self.sleep.state,
                    "trust_state": "UNKNOWN",
                    "model": self.model.status()["provider"],
                    "fallback": self.model.status()["mock_mode"],
                    "memories_used": [],
                    "memories_written": [],
                    "notes": [],
                }
        language = self.cognition.language
        fusion = self.cognition.memory_fusion
        owner_turn = fusion is not None and fusion.is_owner_private(conversation_id)
        request = TurnRequest(
            text, conversation_id, message_id, allow_group_memory_recall=owner_turn and memory_start is None,
        )
        turn_context = language.context(request)
        group_query = group_recall_query(text, turn_context.quoted_message) if request.allow_group_memory_recall else ""
        if group_query:
            turn_context = replace(
                turn_context, chat_recall=None, chat_query_attempted=False,
                recall_from_quote=False, recall_query_text=None,
            )
        turn_trace = empty_trace(turn_context.quoted_message)
        turn_trace["history_truncated"] = turn_context.history_truncated
        history_query = turn_context.chat_recall or {}
        query_succeeded = history_query.get("queried") is True
        turn_trace.update(recall_from_quote=turn_context.recall_from_quote,
                          chat_query_attempted=turn_context.chat_query_attempted,
                          chat_query_succeeded=query_succeeded,
                          chat_query_result_count=(history_query["user_count"] + history_query["assistant_count"]
                                                   if query_succeeded else None))
        if group_query:
            analysis = LanguageAnalysis(
                turn_context.request, (LanguageClaim(text, text, 0, len(text), kind="question"),),
                is_question=True, understanding=group_query, retrieval_query=group_query,
                provider="local-group-memory", refers_to_memory=True,
            )
        else:
            analysis = language.analyze(turn_context)
        is_correction = not analysis.is_question and (
            (len(analysis.claims) == 1 and analysis.claims[0].kind == "correction")
            or (analysis.degraded and classify_dialogue(text[memory_start or 0:]).kind == "correction")
        )
        local_write_reply = memory_start is not None or is_correction
        resolved_target = language.correction_target(turn_context, analysis)
        # 兼容旧参数，但不得凭一个外部 ID 越过本会话的纠正定位。
        correction_target = resolved_target if correction_target in (None, resolved_target) else None
        self.emotion.apply_from_dialogue(turn_context, analysis)
        observer = self.cognition.m02_shadow
        observation = observer.begin_canary(turn_context) if observer is not None and not group_query else None
        options = {"group_query": group_query} if group_query else {}
        if observation is not None:
            options["observation"] = observation
        result = self.cognition.analyze(text, context=turn_context, analysis=analysis, **options)
        turn_trace["memory_hits"] = [{"id": item["id"], "score": item["score"]} for item in result.memories]
        # 学习环信号通道 1：对话不确定性登记知识缺口（不阻断对话）
        if self.learning is not None:
            self.learning.observe_dialogue(text, result)
        prompt = self.personality.build_prompt()
        expression_plan = language.expression(
            turn_context, analysis, result, PersonaView(prompt, self.emotion.current().dominant),
        )
        model_response = None
        if group_query and (is_group_transcript_request(group_query) or not result.reply_memories):
            model_response = ModelResponse(GROUP_MEMORY_UNAVAILABLE, "local-group-history", "group-memory", 0)
        elif turn_context.chat_recall is not None and memory_start is None:
            if query_succeeded:
                recall_reply = factual_reply(history_query, turn_context.recall_query_text or text)
            elif history_query.get("error") == "quote_time_unavailable":
                recall_reply = QUOTE_TIME_UNKNOWN
            elif history_query.get("error") == "quote_question_incomplete":
                recall_reply = QUOTE_QUESTION_INCOMPLETE
            else:
                recall_reply = QUERY_NOT_VERIFIED
            model_response = ModelResponse(
                recall_reply, "local-chat-recall", "conversation-records", 0,
            )
        elif analysis.recent_recall is not None:
            model_response = ModelResponse(
                analysis.recent_recall.reply, "local-context", "conversation-records", 0,
            )
        elif not local_write_reply:
            messages = self.cognition.build_messages(
                text, result, prompt, self.sleep.state,
                turn_context=turn_context, expression_plan=expression_plan,
                context_filter_enabled=self.settings.context_filter_enabled,
                context_filter_max_items=self.settings.context_filter_max_items,
                context_filter_max_chars=self.settings.context_filter_max_chars,
                prompt_memory_max_chars=self.settings.prompt_memory_max_chars,
                prompt_memory_item_max_chars=self.settings.prompt_memory_item_max_chars,
                turn_trace=turn_trace,
            )
            turn_trace["model_called"] = True
            if observation is not None:
                capture_prompt(observation, observer.canary_identity[0], messages, bool(turn_trace["candidate_count"]))
            model_response = self.model.generate(
                messages,
                context={
                    "trust_state": result.trust_state,
                    "usage_channel": "qq_private" if conversation_id.startswith("qq:private:") else "backend",
                    "is_question": result.is_question,
                    "memories": result.reply_memories,
                    "emotion": self.emotion.describe(),
                    "personality_hint": "温和、诚实、重视连续性与边界",
                    "task_features": {
                        "text": text,
                        "context_chars": sum(len(item.content) for item in turn_context.history),
                        "context_items": len(turn_context.history),
                        "followup": bool(analysis.clarifications) or analysis.refers_to_memory,
                        "correction": is_correction,
                        "identity_sensitive": bool(result.conflicts) or result.needs_judgment,
                        "multi_material": len(result.evidences) > 1 or bool(result.conflicts),
                    },
                },
            )
            if (
                not analysis.clarifications and result.risk == "low"
                and (analysis.is_question or all(
                    claim.kind in {"statement", "unparsed"} for claim in analysis.claims
                ))
            ):
                reply = strip_redundant_reference_probe(model_response.text, turn_context)
                if reply:
                    model_response = replace(model_response, text=reply)
            if (
                not analysis.is_question and not analysis.clarifications and analysis.claims
                and all(claim.kind in {"statement", "unparsed"} for claim in analysis.claims)
                and result.risk == "low"
            ):
                reply = strip_trailing_probe(model_response.text)
                if reply:
                    model_response = replace(model_response, text=reply)
        if model_response is not None and model_response.provider not in {
            "local-context", "local-chat-recall", "local-group-history",
        }:
            has_group_memory = any(str(item.get("source_ref", "")).startswith("qq_group:")
                                   for item in result.reply_memories)
            reply = guard_grounding(
                model_response.text, text, turn_context.history, turn_context.quoted_message,
                group_memory_recall=has_group_memory, trace=turn_trace,
            )
            if reply == model_response.text:
                reply = guard_reply(reply, turn_context, group_memory_recall=has_group_memory)
            turn_trace["reply_guard_rewritten"] = reply != model_response.text
            model_response = replace(model_response, text=reply)
        notes = list(result.notes)
        if model_response is not None and model_response.error and "模型用量账本不可用" in model_response.error:
            notes.append("模型用量账本不可用，本轮没有产生可确认的云端用量。")
        if expression_plan.degraded:
            notes.append("表达策略暂不可用，本轮使用默认表达指导。")
        if result.needs_judgment and result.judgment:
            notes.append(
                f"独立审判建议：{result.judgment.recommendation}"
                f"（风险 {result.judgment.risk}）"
            )
        memories_written: list[dict[str, Any]] = []
        fact_count = 0
        write_failed = False
        has_memory_payload = memory_start is None or bool(text[memory_start:].strip("。！？!? "))
        with self.subject.important_write_guard() as writes_allowed:
            writes_paused = not writes_allowed
            if writes_paused:
                notes.append("重要写入已暂停：本次不写入新记忆。")
            elif has_memory_payload and not group_query:
                for candidate in self.cognition.memory_candidates(text, result, correction_target=correction_target):
                    try:
                        if owner_turn:
                            candidate.tags.append(fusion.owner_tag)
                            with self.memory.db.transaction(immediate=True):
                                memory = self.memory.write(candidate)
                                fusion.align_private_preference(memory, conversation_id)
                        else:
                            memory = self.memory.write(candidate)
                    except (sqlite3.Error, OSError):
                        if not local_write_reply:
                            raise
                        write_failed = True
                        notes.append("本轮有记忆写入未能确认。")
                        break
                    if "context:correction_pending" in memory.tags:
                        notes.append("尚未定位被纠正的陈述，请确认具体要修改哪条信息。")
                    memories_written.append(memory.to_public_dict())
                    if (memory_start is not None and memory.source_type == SourceType.USER_PROVIDED.value
                            and not memory.is_context_only and memory.lifecycle != Lifecycle.ARCHIVED.value):
                        fact_count += 1
                if memories_written:
                    self.ais.confirm_after_change("正常对话记忆写入")
        if local_write_reply:
            full_fact_write = bool(fact_count) and fact_count == len(memories_written) and not write_failed
            correction_applied = not write_failed and any(
                "context:correction" in item["tags"] and item["lifecycle"] != Lifecycle.ARCHIVED.value
                for item in memories_written
            )
            if not has_memory_payload:
                reply = "你想让我记住什么？"
            elif writes_paused:
                reply = "记忆写入已暂停，这次没有保存新的记忆。"
            elif write_failed:
                saved = f"已确认保存了 {len(memories_written)} 条记录。" if memories_written else ""
                reply = ("这次未能确认更正已保存，原记录的更新还不确定。"
                         if is_correction else saved + "这次有内容未能确认保存成功，你可以稍后再让我记一次。")
            elif is_correction:
                if correction_applied:
                    reply = "更正已生效，我会按你这次的说法来回忆。"
                elif memories_written:
                    reply = "我保存了这次的更正请求，这次没有改动原记录。可以再说明你想改的是哪一句。"
                else:
                    reply = "这次没有保存更正。可以再说明原来是哪句话，以及要改成什么。"
            elif full_fact_write:
                reply = "记住了，我已把这条内容存为你提供的信息。"
            elif fact_count:
                reply = "已保存可以确认的部分。其余内容已保留为记录，还不能作为确定信息来回忆。"
            elif memories_written:
                reply = "这段话已保留为记录，还不能作为确定信息来回忆。你可以再说清楚想让我记住哪一条。"
            else:
                reply = "这次还没有存下新记忆。可以具体说说你想让我记住的内容。"
            write_confirmed = correction_applied if is_correction else full_fact_write
            if not write_confirmed and result.trust_state == TrustState.CONFIDENT.value:
                result.trust_state = TrustState.UNCERTAIN.value
            model_response = ModelResponse(reply, "local-memory", "memory-correction" if is_correction else "memory-write", 0)
        audit_id = self.blackbox.record(
            "conversation_turn",
            actor=self.subject.subject_id,
            summary=truncate(text, 100),
            decision=result.trust_state,
            risk=result.risk,
            evidence_refs=(
                [memory["id"] for memory in memories_written] +
                [item.reference for item in result.evidences
                 if item.source_type == "CONVERSATION_RECORD" and item.reference]
            ),
            payload={
                "trust_state": result.trust_state,
                "risk": result.risk,
                "model": model_response.provider,
                "fallback": model_response.fallback,
                "memory_ids": [memory["id"] for memory in memories_written],
                "memory_write_unconfirmed": write_failed,
            },
        )
        if observation is not None:
            capture_result(observation, result, model_response.text)
            observer.record_canary(observation)
        return {
            "reply": model_response.text,
            "queued": False,
            "woke": False,
            "trust_state": result.trust_state,
            "risk": result.risk,
            "plan": result.plan,
            "memories_used": result.memories,
            "turn_trace": turn_trace,
            "memories_written": memories_written,
            "conflicts": result.conflicts,
            "notes": notes,
            "model": model_response.provider,
            "model_name": model_response.model,
            "fallback": model_response.fallback,
            "sources": model_response.sources,
            "model_error": model_response.error,
            "link_open_requests": [] if local_write_reply else _link_open_requests(text),
            "language": {
                "provider": analysis.provider, "degraded": analysis.degraded,
                "error_code": analysis.error_code,
                "uncertainty_reason": result.uncertainty_reason,
                "context_available": turn_context.history_available,
                "history_truncated": turn_context.history_truncated,
                "expression_provider": expression_plan.provider,
                "expression_degraded": expression_plan.degraded,
            },
            "audit_id": audit_id,
        }

    def analyze_video(self, file_path: str, question: str = "") -> dict[str, Any]:
        """按用户请求临时分析本地视频，不自动写入长期记忆。"""
        from model.video_processor import VideoProcessor

        result = VideoProcessor(self.settings).analyze(
            file_path,
            question,
            personality_prompt=self.personality.build_prompt(),
        )
        audit_id = self.blackbox.record(
            "video_analysis",
            actor=self.subject.subject_id,
            summary="完成一次本地视频分析",
            decision="USER_REQUESTED",
            risk="low",
            payload={
                "duration_seconds": result["duration_seconds"],
                "frames_analyzed": result["frames_analyzed"],
                "transcript_characters": len(result["transcript"]),
                "model": result["model"],
                "fallback": result["fallback"],
            },
        )
        result["audit_id"] = audit_id
        return result

    # ---------- 笔记本前置摄像头视觉感知 ----------
    def _vision_gate_error(self) -> str | None:
        if not getattr(self.settings, "vision_enabled", True):
            return "视觉感知功能当前已关闭（DH_VISION_ENABLED=false）。"
        if self.sleep.sleeping:
            return "爱莉希雅正在睡眠中，暂不开启摄像头。"
        if self.ais.safe_mode or self.subject.state.safe_mode:
            return "主体当前处于安全模式，已禁止开启摄像头。"
        return None

    def list_vision_devices(self, max_probe: int = 4) -> list[dict[str, Any]]:
        gate_err = self._vision_gate_error()
        if gate_err:
            raise RuntimeError(gate_err)
        from vision.camera_capture import list_cameras

        return [
            {"index": d.index, "name": d.name, "backend": d.backend}
            for d in list_cameras(max_probe=max_probe)
        ]

    def look_around(
        self,
        question: str = "",
        *,
        camera_index: int | None = None,
        frame_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """按需通过前置摄像头看一眼外部景象，仅保留内存处理，不自动写入长期记忆。"""
        gate_err = self._vision_gate_error()
        if gate_err:
            self.blackbox.record(
                "webcam_vision",
                actor=self.subject.subject_id,
                summary="拒绝摄像头抓拍请求",
                decision="DENIED",
                risk="low",
                payload={"reason": gate_err},
            )
            raise RuntimeError(gate_err)

        from vision.camera_capture import capture_snapshot, encode_jpeg_bytes
        from vision.vision_processor import VisionProcessor
        from PIL import Image
        import io

        if frame_bytes is not None:
            from PIL import UnidentifiedImageError
            from vision.vision_processor import VisionError
            try:
                with Image.open(io.BytesIO(frame_bytes)) as img:
                    jpeg_bytes, width, height = encode_jpeg_bytes(
                        img,
                        max_side=self.settings.vision_max_side,
                        quality=self.settings.vision_jpeg_quality,
                    )
            except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
                raise VisionError("无法解析上传的图片数据") from exc
            cam_idx = -1
        else:
            cam_idx = (
                self.settings.vision_camera_index
                if camera_index is None
                else int(camera_index)
            )
            captured = capture_snapshot(
                cam_idx,
                warmup_frames=self.settings.vision_warmup_frames,
                max_side=self.settings.vision_max_side,
                quality=self.settings.vision_jpeg_quality,
            )
            jpeg_bytes = captured.jpeg_bytes
            width = captured.width
            height = captured.height

        result = VisionProcessor(self.settings).analyze_frame(
            jpeg_bytes,
            question=question,
            personality_prompt=self.personality.build_prompt(),
            watch_mode=False,
        )
        audit_id = self.blackbox.record(
            "webcam_vision",
            actor=self.subject.subject_id,
            summary="完成一次摄像头视觉观察",
            decision="USER_REQUESTED",
            risk="low",
            payload={
                "camera_index": cam_idx,
                "width": width,
                "height": height,
                "backend": result.backend,
                "model": result.model,
                "fallback": result.fallback,
            },
        )
        return {
            "reply": result.reply,
            "description": result.description,
            "backend": result.backend,
            "model": result.model,
            "provider": result.provider,
            "fallback": result.fallback,
            "width": width,
            "height": height,
            "camera_index": cam_idx,
            "audit_id": audit_id,
        }

    def start_vision_watch(
        self,
        *,
        camera_index: int | None = None,
        max_minutes: int | None = None,
        on_share: Any = None,
    ) -> dict[str, Any]:
        gate_err = self._vision_gate_error()
        if gate_err:
            raise RuntimeError(gate_err)

        from vision.vision_processor import VisionProcessor
        from vision.watch_session import WatchSessionManager

        if on_share is not None:
            self._vision_watch_callback = on_share

        def _handle_frame(jpeg_bytes: bytes) -> None:
            if self._vision_gate_error() is not None:
                return
            res = VisionProcessor(self.settings).analyze_frame(
                jpeg_bytes,
                personality_prompt=self.personality.build_prompt(),
                watch_mode=True,
            )
            if res.no_action or not res.reply:
                return
            self.blackbox.record(
                "webcam_vision_watch",
                actor=self.subject.subject_id,
                summary="持续观察触发一次主动分享",
                decision="ALLOWED",
                risk="low",
                payload={"backend": res.backend, "model": res.model},
            )
            if self._vision_watch_callback is not None:
                self._vision_watch_callback(res.reply, res)

        if self._vision_watch is None:
            self._vision_watch = WatchSessionManager(
                self.settings,
                on_observation=_handle_frame,
                can_continue=lambda: self._vision_gate_error() is None,
            )
        status = self._vision_watch.start(camera_index=camera_index, max_minutes=max_minutes)
        self.blackbox.record(
            "webcam_vision_watch",
            actor=self.subject.subject_id,
            summary="开启持续观察模式",
            decision="USER_REQUESTED",
            risk="low",
            payload={"camera_index": status["camera_index"], "backend": status["backend"]},
        )
        return status

    def stop_vision_watch(self, reason: str = "user_requested") -> dict[str, Any]:
        if self._vision_watch is None:
            return {"running": False, "backend": self.settings.vision_backend}
        status = self._vision_watch.stop(reason=reason)
        self.blackbox.record(
            "webcam_vision_watch",
            actor=self.subject.subject_id,
            summary="关闭持续观察模式",
            decision="USER_REQUESTED",
            risk="low",
            payload={"reason": reason},
        )
        return status

    def vision_watch_status(self) -> dict[str, Any]:
        if self._vision_watch is None:
            return {
                "running": False,
                "camera_index": self.settings.vision_camera_index,
                "backend": self.settings.vision_backend,
                "remaining_seconds": 0,
            }
        return self._vision_watch.status()

    def vision_preview_jpeg(self) -> bytes | None:
        if self._vision_watch is None:
            return None
        return self._vision_watch.latest_preview_jpeg()

    # ---------- 记忆访问主权 ----------
    def decide_memory_access(
        self, request: AccessRequest, evaluation: AccessEvaluation
    ) -> SubjectDecision:
        memories = []
        for memory_id in request.target_ids:
            try:
                memory = self.memory.get(memory_id)
            except KeyError:
                continue
            if not memory.is_group_learning:
                memories.append(memory)
        surface_ids = [
            memory.id for memory in memories
            if memory.protection_level == ProtectionLevel.NORMAL.value
            and memory.source_type != "DREAM"
            and memory.mem_type != MemoryType.PERSONALITY.value
        ]
        if evaluation.sensitivity in {"core", "dream"}:
            return SubjectDecision("refuse", "核心/人格/梦境内容不对外披露")
        if not memories:
            return SubjectDecision("refuse", "目标记忆不存在")

        stress = self.emotion.current().stress
        if request.requester_kind in {"ai", "tool"}:
            if not surface_ids:
                return SubjectDecision("refuse", "跨 AI 仅允许表层摘要，当前无可用表层记忆")
            return SubjectDecision(
                "summary", "跨 AI 访问仅提供表层摘要",
                granted_level="A1", allowed_ids=surface_ids, duration_hours=1.0,
            )
        if request.requester_kind == "developer":
            if not surface_ids:
                return SubjectDecision("refuse", "开发者访问不覆盖该记忆")
            return SubjectDecision(
                "summary", "开发者仅获得表层摘要",
                granted_level="A1", allowed_ids=surface_ids, duration_hours=1.0,
            )
        if request.requester_kind == "user":
            if evaluation.sensitivity == "surface" and stress < 0.75:
                return SubjectDecision(
                    "partial", "用户查看表层记忆，经主体审核",
                    granted_level="A2", allowed_ids=surface_ids,
                    duration_hours=min(2.0, request.duration_hours or 2.0),
                )
            allowed = [memory.id for memory in memories]
            return SubjectDecision(
                "summary", "仅提供摘要级内容",
                granted_level="A1", allowed_ids=allowed,
                duration_hours=min(1.0, request.duration_hours or 1.0),
            )
        return SubjectDecision("refuse", "未知申请者类型")

    def request_memory_access(
        self,
        requester: str,
        target_ids: list[str],
        *,
        requester_kind: str = "user",
        purpose: str = "查看记忆",
        requested_level: str = "A2",
        scope: str = "content",
        duration_hours: float = 1.0,
    ) -> dict[str, Any]:
        request = AccessRequest(
            requester=requester,
            requester_kind=requester_kind,
            purpose=purpose,
            target_ids=target_ids,
            requested_level=requested_level,
            scope=scope,
            duration_hours=duration_hours,
        )
        result = self.msm.request_access(request)
        return {
            "request_id": result.request_id,
            "decision": result.decision,
            "granted_level": result.granted_level,
            "items": result.items,
            "reason": result.reason,
            "consent_id": result.consent_id,
            "audit_event_id": result.audit_event_id,
        }

    def request_memory_deletion(self, memory_id: str, reason: str) -> dict[str, Any]:
        return self.msm.request_deletion(
            "user", memory_id, reason,
            emotion=self.emotion.current().to_dict(),
        )

    def decide_memory_deletion(self, memory_id: str, decision: str, note: str = "") -> dict[str, Any]:
        result = self.msm.decide_deletion(memory_id, decision, note=note)
        self.ais.confirm_after_change("主体确认记忆删除决定")
        return result

    # ---------- 检索与审计 ----------
    def memory_search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        return [
            {
                "id": item.memory.id,
                "summary": item.memory.preview(160),
                "source_type": item.memory.source_type,
                "type": item.memory.mem_type,
                "lifecycle": item.memory.lifecycle,
                "score": round(item.score, 4),
                "protected": item.memory.protected,
            }
            for item in self.memory.search(query, limit=limit)
        ]

    def read_blackbox(self, purpose: str = "主体审计", include_payload: bool = False) -> list[dict]:
        return self.blackbox.read_audit(
            approved_by=self.subject.subject_id,
            purpose=purpose,
            include_payload=include_payload,
        )

    def verify_blackbox(self) -> dict[str, Any]:
        return self.blackbox.verify_integrity()

    def audit_summary(self) -> dict[str, Any]:
        return self.blackbox.redacted_summary(self.subject.subject_id)

    def record_link_audit(
        self,
        *,
        actor: str,
        url_sha256: str,
        scheme: str,
        host: str,
        risk: str,
        reasons: list[str],
        decision: str,
        result: str,
        stage: str,
        rule_version: str,
        source: str = "",
    ) -> str | None:
        target = host or scheme or "unknown"
        return self.blackbox.record(
            "link_open_audit",
            actor=actor,
            summary=f"链接审查：{target} -> {decision}",
            decision=f"{stage}:{decision}:{result}",
            risk=risk,
            rule_version=rule_version,
            result=result,
            payload={
                "url_sha256": url_sha256,
                "scheme": scheme,
                "host": host,
                "risk": risk,
                "reasons": reasons,
                "decision": decision,
                "result": result,
                "stage": stage,
                "source_sha256": (
                    hashlib.sha256(
                        source.encode("utf-8", errors="surrogatepass")
                    ).hexdigest()
                    if source else ""
                ),
            },
        )

    # ---------- 自我更新需求单 ----------
    def propose_self_update(
        self,
        *,
        source: str,
        title: str,
        reason: str,
        evidence: Any,
        acceptance: str,
        risk_level: str,
    ) -> dict[str, Any]:
        if self.update_requests is None:
            raise RuntimeError("自我更新需求单管理未接入")
        return self.update_requests.create(
            source=source, title=title, reason=reason, evidence=evidence,
            acceptance=acceptance, risk_level=risk_level,
        )

    def list_self_updates(
        self, *, status: str | None = None, limit: int = 20,
    ) -> list[dict[str, Any]]:
        if self.update_requests is None:
            raise RuntimeError("自我更新需求单管理未接入")
        return self.update_requests.list(status=status, limit=limit)

    # ---------- 人格演化 ----------
    def propose_personality_change(
        self, layer: str, key: str, delta: float, reason: str,
        *, independent_sources: int = 1,
    ) -> dict[str, Any]:
        if self.subject.state.important_writes_paused:
            return {
                "applied": False,
                "judgment": {
                    "recommendation": "block",
                    "risk": "high",
                    "reasons": ["重要写入已暂停"],
                },
            }
        opinion = self.judgment.review_personality_change(
            layer, key, delta, independent_sources, independent_sources
        )
        if opinion.blocking or opinion.recommendation == "block":
            return {"applied": False, "judgment": opinion.as_dict()}
        with self.subject.important_write_guard() as writes_allowed:
            if not writes_allowed:
                return {
                    "applied": False,
                    "judgment": {
                        "recommendation": "block",
                        "risk": "high",
                        "reasons": ["人格审批期间重要写入已被暂停"],
                    },
                }
            change = self.personality.propose_change(
                layer, key, delta, reason=reason,
                evidence=opinion.recommendation,
                independent_sources=independent_sources,
            )
            if change["status"] == "APPLIED":
                self.ais.confirm_after_change("人格渐进变化")
        return {"applied": change["status"] == "APPLIED",
                "change": change, "judgment": opinion.as_dict()}

    def approve_personality_change(self, change_id: str, approved: bool, note: str = "") -> bool:
        with self.subject.important_write_guard() as writes_allowed:
            if not writes_allowed:
                return False
            result = self.personality.approve_change(change_id, approved, note=note)
            if result:
                self.ais.confirm_after_change("主体确认人格变化")
            return result

    def reflect_interaction_personality(self, *, min_user_turns: int = 5) -> dict[str, Any]:
        with self.subject.important_write_guard() as writes_allowed:
            if not writes_allowed:
                return {"evolved": False, "reason": "writes_paused", "changes": []}
            result = self.sleep.personality_evolver.reflect(min_user_turns=min_user_turns)
            if result.get("evolved"):
                self.ais.confirm_after_change("日常相处人格渐进演化")
            return result

    # ---------- 睡眠与梦境 ----------
    def consider_sleep(self, force: bool = False) -> dict[str, Any]:
        return self.sleep.consider_sleep(force=force)

    def sleep_now(self, minutes: int | None = None, *, force: bool = False) -> dict[str, Any]:
        decision = self.sleep.consider_sleep(force=force)
        if not decision["sleep"]:
            return decision
        return self.sleep.begin_sleep(minutes, reason="爱莉希雅自主睡眠", force=force)

    def wake(self, reason: str = "自主醒来") -> dict[str, Any]:
        return self.sleep.wake(reason=reason)

    def request_specific_dream(self, description: str) -> dict[str, Any]:
        return self.sleep.request_specific_dream(description)

    def dreams(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.sleep.dreams(limit)

    def decide_dream(
        self, dream_id: str, decision: str, note: str = "", *,
        requester_kind: str = "subject", level: str = "A4",
    ) -> dict[str, Any]:
        return self.sleep.decide_dream(
            dream_id, decision, note=note, requester_kind=requester_kind, level=level,
        )

    def decay_dream_echoes(self, elapsed_hours: float) -> dict[str, Any]:
        return self.sleep.echo_decay(elapsed_hours)

    @staticmethod
    def _parse_sleep_decision_json(text: str) -> dict[str, Any] | None:
        raw = (text or "").strip()
        if not raw:
            return None
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
        parsed = json_loads(raw, None)
        if not isinstance(parsed, dict):
            start = raw.find("{")
            end = raw.rfind("}")
            if start != -1 and end > start:
                parsed = json_loads(raw[start:end + 1], None)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("sleep"), bool):
            return None
        return parsed

    def decide_sleep_autonomously(self, *, now_dt: datetime | None = None) -> dict[str, Any]:
        """由爱莉希雅结合当前真实状态与时间自主决定是否入睡及睡多久。"""
        current_dt = now_dt or now()
        emotion = self.emotion.current()
        memory_pressure = self.sleep._recent_memory_pressure()
        last_sleep_hours = self.sleep._hours_since_last_sleep()
        trigger = self.sleep.trigger.evaluate(
            fatigue=1.0 - emotion.energy,
            attention=emotion.attention,
            stress=emotion.stress,
            memory_pressure=memory_pressure,
            resource_pressure=0.2,
            last_sleep_hours=last_sleep_hours,
        )
        if self.model.mock_mode:
            return {
                "sleep": False,
                "reason": "model_unavailable",
                "decided_by": "model_unavailable",
                "trigger": trigger,
            }
        local = current_dt.astimezone()
        part = (
            "凌晨" if local.hour < 5 else "早上" if local.hour < 11 else "中午" if local.hour < 14
            else "下午" if local.hour < 18 else "晚上" if local.hour < 22 else "深夜"
        )
        idle_sec = self.sleep.last_user_message_idle_seconds(current_dt)
        idle_desc = "暂无对话记录" if idle_sec is None else f"约 {int(idle_sec // 60)} 分钟前"
        today_count = self.sleep.today_sleep_count(current_dt)
        system_prompt = (
            f"{self.personality.build_prompt()}\n\n"
            "现在没有人在对你说话，你需要自己感受当前状态并决定此刻要不要去睡一觉。\n"
            f"当前本地时间：{local:%Y-%m-%d %H:%M}（{part}）。\n"
            f"当前情绪：{emotion.dominant}，精力={emotion.energy:.2f}，压力={emotion.stress:.2f}，"
            f"注意力={emotion.attention:.2f}，效价={emotion.valence:.2f}。\n"
            f"距上次睡眠结束：约 {last_sleep_hours:.1f} 小时；今日已睡眠次数：{today_count}。\n"
            f"对方上次和你说话：{idle_desc}；近期未整合记忆压力：{memory_pressure:.2f}。\n"
            f"生理参考评分：{trigger['score']}（仅供参考，是否入睡、睡多久完全由你自己决定）。\n\n"
            "请只输出严格 JSON（不要附加解释文字），格式：\n"
            '{"sleep": true或false, "minutes": 30到180之间的整数, "reason": "你的真实想法（30字内）", '
            '"goodnight_note": "如果决定去睡，想轻声留给对方的一句话，可为空"}'
        )
        try:
            response = self.model.generate(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": "请做出你此刻的睡眠决定。"},
                ],
                context={"purpose": "sleep_decision", "no_web": True},
            )
        except Exception:
            return {
                "sleep": False,
                "reason": "model_unavailable",
                "decided_by": "model_unavailable",
                "trigger": trigger,
            }
        if response.fallback or response.provider == "mock":
            return {
                "sleep": False,
                "reason": "model_unavailable",
                "decided_by": "model_unavailable",
                "trigger": trigger,
            }
        parsed = self._parse_sleep_decision_json(response.text)
        if parsed is None:
            return {
                "sleep": False,
                "reason": "invalid_decision_json",
                "decided_by": "model_unavailable",
                "trigger": trigger,
            }
        want_sleep = bool(parsed["sleep"])
        raw_minutes = parsed.get("minutes")
        try:
            minutes = int(raw_minutes) if raw_minutes is not None else self.settings.default_sleep_minutes
        except (TypeError, ValueError):
            minutes = self.settings.default_sleep_minutes
        minutes = max(15, min(180, minutes))
        reason = truncate(str(parsed.get("reason") or "").strip(), 120) or (
            "想休息一下" if want_sleep else "现在还不想睡"
        )
        goodnight_note = truncate(str(parsed.get("goodnight_note") or "").strip(), 120)
        self.blackbox.record(
            "sleep_consideration",
            actor="elysia",
            summary="爱莉希雅自主评估是否进入睡眠",
            decision="sleep" if want_sleep else "stay_awake",
            risk="low",
            payload={
                "reason": reason,
                "minutes": minutes if want_sleep else None,
                "trigger": trigger,
                "decided_by": "elysia",
            },
        )
        return {
            "sleep": want_sleep,
            "minutes": minutes,
            "reason": reason,
            "goodnight_note": goodnight_note,
            "trigger": trigger,
            "decided_by": "elysia",
        }

    def auto_sleep_check(
        self, *, dry_run: bool | None = None, now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        """受前置护栏保护的自主入睡检查入口（供心跳与 API 调用）。"""
        effective_dry_run = self.settings.sleep_auto_dry_run if dry_run is None else dry_run
        gate = self.sleep.check_auto_sleep_gates(now_dt=now_dt)
        if not gate["allowed"]:
            return {"checked": False, "slept": False, "gate": gate}
        decision = self.decide_sleep_autonomously(now_dt=now_dt)
        if not decision["sleep"]:
            return {
                "checked": True,
                "slept": False,
                "dry_run": effective_dry_run,
                "decision": decision,
            }
        if effective_dry_run:
            return {
                "checked": True,
                "slept": False,
                "dry_run": True,
                "decision": decision,
            }
        started = self.sleep.start_realtime_sleep(
            decision["minutes"],
            reason=decision["reason"],
            decided_by="elysia",
            now_dt=now_dt,
        )
        return {
            "checked": True,
            "slept": bool(started.get("slept")),
            "dry_run": False,
            "decision": decision,
            "session": started,
        }

    # ---------- 目标 ----------
    def create_goal(self, title: str, description: str = "", **kwargs: Any) -> dict[str, Any]:
        return self.goals.create_goal(title, description, **kwargs)

    def execute_goal(
        self, goal_id: str, user_authorized: bool = False, *, grant_id: str | None = None,
    ) -> dict[str, Any]:
        if self.ais.safe_mode or self.subject.state.safe_mode:
            return {
                "executed": False,
                "reason": "安全模式已启用，目标执行未开始",
                "goal": self.goals.get(goal_id),
            }
        if self.subject.state.important_writes_paused:
            return {
                "executed": False,
                "reason": "重要写入已暂停，目标执行未开始",
                "goal": self.goals.get(goal_id),
            }
        result = self.goals.execute(goal_id, user_authorized=user_authorized, grant_id=grant_id)
        if result.get("executed"):
            self.ais.confirm_after_change("自主目标执行后的经验写入")
            # 学习环信号通道 2：未完成目标 → 知识缺口
            if self.learning is not None:
                self.learning.observe_goal_result(result["goal"], result["evaluation"])
        return result

    # ---------- 学习环（P0 阶段 1） ----------
    def learning_cycle(self) -> dict[str, Any]:
        """吸收既有缺口扫描 → 好奇队列 → 主体自主审议立项。"""
        if self.learning is None:
            return {"decision": "DISABLED", "narrative": "学习环未启用。"}
        self.learning.pull_from_gap_detector()
        return self.learning.deliberate()

    def suggest_public_research(self, topic: str) -> dict[str, Any]:
        topic = " ".join(topic.split())
        if not topic or len(topic) > 80:
            return {"error": "请输入 1 至 80 字的可公开搜索主题。"}
        if self.learning is None:
            return {"error": "当前不能登记研究主题。"}
        with self.subject.important_write_guard() as writes_allowed:
            if not writes_allowed:
                return {"error": "当前不能登记研究主题。"}
            with self.memory.db.transaction():
                return self.learning.enqueue(
                    topic, reason="用户将此主题加入可联网的候选列表", source=PUBLIC_RESEARCH_SOURCE,
                )

    def research_cycle(self) -> dict[str, Any]:
        if self.learning is None or self.learning_sessions is None:
            return {"decision": "DISABLED", "reason": "学习环未启用"}
        if self.sleep.sleeping or self.subject.state.important_writes_paused or not self.blackbox.healthy:
            return {"decision": "PAUSED", "reason": "睡眠、安全或审计状态暂不允许联网研究"}
        status = self.model.status()
        if not status["web_search_enabled"] or status["mock_mode"]:
            return {"decision": "WEB_UNAVAILABLE", "reason": "当前没有可用的 DeepSeek 联网模型"}
        with self.subject.important_write_guard() as writes_allowed:
            if not writes_allowed:
                return {"decision": "PAUSED", "reason": "重要写入已暂停"}
            with self.memory.db.transaction():
                chosen = self.learning.deliberate(public_web=True)
        if chosen["decision"] != "ADOPTED":
            return chosen
        return {
            "decision": "ADOPTED", "topic": chosen["topic"], "narrative": chosen["narrative"],
            **self.learning_sessions.research_public_web(chosen["session_id"], chosen["reason"]),
        }

    def web_research_notes(self) -> list[dict[str, Any]]:
        return self.learning_sessions.web_research_notes() if self.learning_sessions else []

    def learning_overview(self) -> dict[str, Any]:
        if self.learning is None:
            return {"queue": [], "budget": {}}
        overview = self.learning.overview()
        # 阶段 2：追加 session 状态与预算信息
        if self.learning_sessions is not None:
            sessions = self.learning_sessions.list_sessions(limit=20)
            overview["sessions"] = sessions
        if self.learning_budget is not None:
            overview["budget"]["daily_remaining"] = self.learning_budget.daily_remaining()
        return overview

    # ---------- 学习环（P0 阶段 2）：执行 + 验证 + 修正 ----------

    def execute_learning(self, session_id: str, *, method: str | None = None) -> dict[str, Any]:
        """执行一次学习方法（用户请教 / 记忆推理 / 模型推演）。"""
        if self.learning_sessions is None:
            return {"error": "learning_sessions 未装配"}
        if self.subject.state.important_writes_paused:
            return {"error": "重要写入已暂停，学习执行未开始"}
        return self.learning_sessions.execute_method(session_id, method=method)

    def verify_learning(self, session_id: str) -> dict[str, Any]:
        """执行完整三级验证（一致性 + 可复述 + 应用）。"""
        if self.learning_sessions is None:
            return {"error": "learning_sessions 未装配"}
        if self.subject.state.important_writes_paused:
            return {"ok": False, "error": "重要写入已暂停，学习验证未开始"}
        return self.learning_sessions.run_verification(session_id)

    def learning_session(self, session_id: str) -> dict[str, Any] | None:
        """查询单个 session 状态。"""
        if self.learning_sessions is None:
            return None
        return self.learning_sessions.get_session(session_id)

    def learning_sessions_list(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """列出学习会话。"""
        if self.learning_sessions is None:
            return []
        return self.learning_sessions.list_sessions(status=status, limit=limit)

    def pause_learning(self, session_id: str, *, reason: str = "主体决定暂停") -> None:
        if self.learning_sessions is not None:
            self.learning_sessions.pause_session(session_id, reason=reason)

    def resume_learning(self, session_id: str) -> None:
        if self.learning_sessions is not None:
            self.learning_sessions.resume_session(session_id)

    def abandon_learning(self, session_id: str, *, reason: str = "主体决定放弃") -> None:
        if self.learning_sessions is not None:
            self.learning_sessions.abandon_session(session_id, reason=reason)

    def complete_learning(self, session_id: str) -> None:
        if self.learning_sessions is not None:
            self.learning_sessions.complete_session(session_id)

    def learning_correction(self, session_id: str, *, note: str) -> dict[str, Any]:
        """修正学习到的错误知识（记忆 confidence × 0.8，方案第八条）。"""
        if self.learning_sessions is None:
            return {"error": "learning_sessions 未装配"}
        return self.learning_sessions.mark_confirmed_wrong(session_id, note=note)

    # ---------- 学习环（P0 阶段 3）：知识网络 + 人格联动 ----------

    def knowledge_graph(self, topic: str) -> dict[str, Any]:
        """查询 topic 相关的知识子图（节点 + 关联边）。用于前端展示知识网络。"""
        if self.learning_integration is None:
            return {"nodes": [], "edges": [], "error": "learning_integration 未装配"}
        return self.learning_integration.knowledge_graph(topic)

    def learning_personality_pending(self) -> list[dict[str, Any]]:
        """查看学习触发的 pending personality changes（保护自然生效的证据）。"""
        try:
            return self.personality.pending_changes()
        except Exception as exc:
            return [{"error": str(exc)}]

    # ---------- 运行状态 ----------
    def proactive_message(
        self, *, usage_request_id: str | None = None, allow_model: bool = True,
    ) -> str | None:
        if self.sleep.sleeping or not self.settings.proactive_enabled:
            return None
        voice = None
        if not allow_model:
            voice = lambda kind, seed: seed
        elif usage_request_id is not None:
            voice = lambda kind, seed: self.proactive_voice(kind, seed, usage_request_id=usage_request_id)
        return self.action.proactive.propose(self.emotion.describe(), self.goals.list(limit=1), voice=voice)

    PROACTIVE_SILENCE = "[沉默]"

    def proactive_voice(
        self, kind: str, seed: str, *, usage_request_id: str | None = None,
    ) -> str | None:
        """用她自己的话说出这次主动交流；返回 None 表示她此刻选择沉默。

        意图（seed）仍由规则组稿决定，这里只负责措辞与"要不要说"。任何不确定都回到
        原意图：开关关闭、模型降级/模拟、调用出错、输出过长。绝不把模拟模型的文字当成她说的话。
        """
        if not self.settings.proactive_voice_enabled or self.model.mock_mode:
            return seed
        try:
            context = {"purpose": "proactive_voice", "no_web": True,
                       "emotion": self.emotion.describe(),
                       "personality_hint": "温和、诚实、重视连续性与边界"}
            if usage_request_id is not None:
                context.update(usage_request_id=usage_request_id, scheduled_proactive=True)
            response = self.model.generate(self._proactive_voice_messages(kind, seed), context=context)
        except Exception:
            return seed
        if response.fallback or response.provider == "mock":
            return seed
        text = " ".join((response.text or "").split())
        if self.PROACTIVE_SILENCE in text:
            return None
        if not text or len(text) > 160:
            return seed
        return text

    def _proactive_voice_messages(self, kind: str, seed: str) -> list[dict[str, str]]:
        local = datetime.now()
        part = ("凌晨" if local.hour < 5 else "早上" if local.hour < 11 else "中午" if local.hour < 14
                else "下午" if local.hour < 18 else "晚上")
        emotion = self.emotion.describe()
        quiet = "暂无记录"
        row = self.memory.db.query_one(
            "SELECT created_at FROM conversation_records WHERE role = 'user' "
            "ORDER BY created_at DESC LIMIT 1"
        )
        if row:
            hours = (now() - parse_iso(row["created_at"])).total_seconds() / 3600
            quiet = "不到 1 小时前" if hours < 1 else f"约 {hours:.0f} 小时前"
        recent = [
            item["message"] for item in self.action.proactive.recent_actions(5)
            if item["status"] == "EXECUTED"
        ][:3]
        recent_block = "；".join(recent) if recent else "（无）"
        system = (
            f"{self.personality.build_prompt()}\n\n"
            "现在没有人在对你说话，是你自己想开口。\n"
            f"当前时间：{local:%Y-%m-%d %H:%M}（{part}）。\n"
            f"当前情绪：{emotion['dominant']}，维度={emotion['dimensions']}。\n"
            f"对方上次和你说话：{quiet}。\n"
            f"你最近主动说过的话（不要重复）：{recent_block}\n"
            f"这次想表达的意思（类别：{kind}）：{seed}\n\n"
            "要求：\n"
            "- 用你自己的语气，只说一两句，不超过 60 字；\n"
            "- 只表达上面这个意思，不得编造你没有做过的事、对方没有说过的话，"
            "也不得声称记得没有提供的内容；\n"
            "- 不要客套开场，不要解释你为什么说这句话；\n"
            f"- 如果此刻你不想打扰对方，只输出：{self.PROACTIVE_SILENCE}"
        )
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "请说出这一句。"},
        ]

    def share_proactive(self, kind: str, message: str) -> str | None:
        """主动分享一条指定内容（如学完某个主题）：同样受睡眠、总开关与权限闸约束。"""
        if self.sleep.sleeping or not self.settings.proactive_enabled:
            return None
        return self.action.proactive.propose_message(kind, message)

    def emergency_wake(self, level: str, reason: str) -> dict[str, Any]:
        return self.sleep.emergency_wake(level, reason)

    def runtime_fault(self, level: str, reason: str) -> dict[str, Any]:
        return self.sleep.fault(level, reason)

    def recover_runtime(self) -> dict[str, Any]:
        return self.sleep.recover_runtime()

    def status(self) -> dict[str, Any]:
        return {
            "subject": self.subject.snapshot(),
            "personality": self.personality.snapshot(),
            "emotion": self.emotion.describe(),
            "memory": self.memory.stats(),
            "model": self.model.status(),
            "sleep": self.sleep.status(),
            "ais": self.ais.status(),
            "guardian": {"note": "Guardian 只能限制执行行为，不能接管主体。"},
            "goals": self.goals.list(limit=5),
            "identity": self.personality.identity().to_dict(),
        }
