"""文字交互、主动交流与通知（说明书 13、38 节）。

睡眠期间普通消息不打断睡眠，进入队列；醒来后按优先级处理。
语音输入/输出为可替换占位实现，不伪装为已经具备真实语音能力。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Callable
import threading
from typing import Any

from core.utils import json_dumps, json_loads, new_id, now_iso
from language.chat_recall import (
    GROUP_HISTORY_UNAVAILABLE, GROUP_MEMORY_UNAVAILABLE, group_memory_question,
    is_group_history_question, is_group_transcript_request,
)
from language.quoted_message import QUOTE_MISSING, QUOTE_UNVERIFIED, is_short_reference
from language.turn_trace import empty_trace, trace_timestamp, TRACE_RETENTION_SECONDS
from storage.database import Database


@dataclass
class Notification:
    notification_id: str
    content: str
    priority: str = "normal"
    created_at: str = field(default_factory=now_iso)


class NotificationManager:
    def __init__(self) -> None:
        self.pending: list[Notification] = []
        # 心跳线程排空、对话线程推送会并发，必须原子
        self._lock = threading.Lock()

    def push(self, content: str, priority: str = "normal") -> Notification:
        notification = Notification(new_id("note"), content, priority)
        with self._lock:
            self.pending.append(notification)
        return notification

    def drain(self) -> list[Notification]:
        with self._lock:
            items = list(self.pending)
            self.pending.clear()
        return items


class ClientMessageConflictError(ValueError):
    pass


class ConversationManager:
    def __init__(self, db: Database, elysia: Any) -> None:
        self.db = db
        self.elysia = elysia
        self.notifications = NotificationManager()
        self.on_resumed_reply: Callable[[str, dict[str, Any], str], None] | None = None
        self._client_messages_lock = threading.RLock()
        self._client_message_results: dict[tuple[str, str], dict[str, Any]] = {}

    def handle_input(self, text: str, priority: str = "E1", conversation_id: str = "default",
                     *, client_message_id: str | None = None,
                     quoted_message: dict | None = None) -> dict[str, Any]:
        metadata = {"session_id": conversation_id, "client_message_id": client_message_id}
        if quoted_message is not None:
            metadata["quoted_message"] = quoted_message
        if client_message_id is not None:
            with self._client_messages_lock:
                existing = self._find_client_message(conversation_id, client_message_id)
                if existing is not None:
                    if json_loads(existing["metadata"], {}).get("quoted_message") != quoted_message:
                        raise ClientMessageConflictError("客户端消息 ID 已用于不同引用")
                    replay = self._replay_client_message(text, conversation_id, client_message_id, existing)
                    if replay is not None:
                        return replay
                message_id = existing["conversation_id"] if existing else self._record("user", text, metadata)
                cache_key = (conversation_id, client_message_id)
                result = self._reply(
                    text, priority, conversation_id, None, message_id,
                    model_result=self._client_message_results.get(cache_key)
                    or self._local_private_reply(text, conversation_id, quoted_message),
                    cache_key=cache_key,
                )
                result["client_message_id"] = client_message_id
                return result
        message_id = self._record("user", text, metadata)
        result = self._reply(text, priority, conversation_id, None, message_id,
                             model_result=self._local_private_reply(text, conversation_id, quoted_message))
        result["client_message_id"] = client_message_id
        return result

    def _local_private_reply(self, text, conversation_id, quoted_message):
        quote = quoted_message or {}
        quoted_question = (quote["text"] if quote.get("status") == "found"
                           and quote.get("sender") == "user" and not quote.get("truncated")
                           and is_short_reference(text) else "")
        fusion = getattr(getattr(self.elysia, "cognition", None), "memory_fusion", None)
        owner = fusion is not None and fusion.is_owner_private(conversation_id)
        if owner and (command_reply := self._public_safe_command(text, fusion)) is not None:
            reply, model = command_reply, "local-public-safe"
        elif owner and (group_memory_question(text) or group_memory_question(quoted_question)
                        or is_group_transcript_request(text) or is_group_transcript_request(quoted_question)):
            if not (is_group_transcript_request(text) or is_group_transcript_request(quoted_question)):
                return None
            reply, model = GROUP_MEMORY_UNAVAILABLE, "local-group-history"
        elif conversation_id.startswith("qq:private:") and (
                is_group_history_question(text) or is_group_history_question(quoted_question)):
            reply, model = GROUP_HISTORY_UNAVAILABLE, "local-group-history"
        elif quote.get("status") in ("unavailable", "unverified"):
            reply = QUOTE_MISSING if quoted_message["status"] == "unavailable" else QUOTE_UNVERIFIED
            model = "local-quote"
        else:
            return None
        return {"reply": reply, "queued": False, "trust_state": "UNKNOWN",
                "model": model, "fallback": False, "memories_written": [], "notes": [],
                "turn_trace": empty_trace(quoted_message)}

    @staticmethod
    def _public_safe_command(text, fusion):
        command, _, argument = text.replace("：", ":", 1).partition(":")
        argument = argument.strip()
        if text == "爱莉公开默契列表":
            rows = fusion.profiles.list()
            return "\n".join(f"{row['profile_id']} [{row['status']}] {row['public_statement']}"
                             for row in rows) or "还没有公开默契。"
        try:
            if command == "爱莉公开默契添加":
                row = fusion.profiles.add(argument)
                return f"已启用公开默契 {row['profile_id']}。"
            if command == "爱莉公开默契批准" and argument:
                fusion.profiles.approve(argument, approval_source="explicit_user")
                return "已批准并启用公开默契。"
            if command == "爱莉公开默契撤回" and argument:
                count = fusion.profiles.revoke(None if argument == "全部" else argument)
                return f"已撤回 {count} 条公开默契。"
        except ValueError as exc:
            return str(exc)
        return None

    def record_private_unsupported(self, session_id: str, event_id: str,
                                   types: list[str], created_at: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO conversation_records "
                        "(conversation_id,role,content,metadata,created_at) VALUES (?,'private_event','',?,?)",
                        ("private_event_" + session_id + "_" + event_id,
                         json_dumps({"session_id": session_id, "unsupported_types": types}), created_at))

    def prune_turn_traces(self, now: float | None = None) -> None:
        cutoff = (trace_timestamp() if now is None else now) - TRACE_RETENTION_SECONDS
        self.db.execute("DELETE FROM conversation_records WHERE role='bridge_trace' "
                        "AND json_extract(metadata,'$.turn_trace.at') < ?", (cutoff,))
        self.db.execute("UPDATE conversation_records SET metadata=json_remove(metadata,'$.turn_trace') "
                        "WHERE role='assistant' AND json_valid(metadata) "
                        "AND json_extract(metadata,'$.turn_trace.at') < ?", (cutoff,))

    def read_turn_trace(self, session_id: str, reply_id: str) -> dict | None:
        row = self.db.query_one("SELECT json_extract(metadata,'$.turn_trace') AS trace FROM conversation_records "
                                "WHERE role IN ('assistant','bridge_trace') AND conversation_id=? AND json_extract(metadata,'$.session_id')=? "
                                "AND json_extract(metadata,'$.turn_trace.at') >= ?",
                                (reply_id, session_id, trace_timestamp() - TRACE_RETENTION_SECONDS))
        return json_loads(row["trace"], None) if row else None

    def record_bridge_trace(self, session_id: str, event_id: str, *, has_quote: bool,
                            quote_found: bool, model_called: bool, reply_guard_rewritten: bool = False) -> str:
        trace_id = "bridge_trace_" + event_id
        trace = empty_trace()
        trace.update(has_quote=has_quote, quote_found=quote_found, model_called=model_called,
                     reply_guard_rewritten=reply_guard_rewritten)
        self.db.execute("INSERT OR IGNORE INTO conversation_records "
                        "(conversation_id,role,content,metadata,created_at) VALUES (?,'bridge_trace','',?,?)",
                        (trace_id, json_dumps({"session_id": session_id, "turn_trace": trace}), now_iso()))
        return trace_id

    def _find_client_message(
        self, conversation_id: str, client_message_id: str,
    ) -> dict[str, Any] | None:
        return self.db.query_one(
            "SELECT * FROM conversation_records WHERE role = 'user' "
            "AND json_extract(metadata, '$.client_message_id') = ? "
            "AND COALESCE(json_extract(metadata, '$.session_id'), 'default') = ?",
            (client_message_id, conversation_id),
        )

    def _replay_client_message(
        self, text: str, conversation_id: str, client_message_id: str, user_row: dict[str, Any],
    ) -> dict[str, Any] | None:
        message_id = user_row["conversation_id"]
        if user_row["content"] != text:
            raise ClientMessageConflictError("客户端消息 ID 已用于不同内容")
        assistant = self.db.query_one(
            "SELECT * FROM conversation_records WHERE role = 'assistant' "
            "AND json_extract(metadata, '$.reply_to') = ?",
            (message_id,),
        )
        if assistant:
            metadata = json_loads(assistant["metadata"], {})
            memories_written = metadata.get("memories_written")
            if not isinstance(memories_written, list):
                memories_written = [
                    {"id": memory_id} for memory_id in metadata.get("memory_ids", [])
                ]
            result = {
                "reply": assistant["content"],
                "trust_state": metadata.get("trust_state") or "UNKNOWN",
                "memories_written": memories_written,
                "model": metadata.get("model"),
                "fallback": bool(metadata.get("fallback")),
                "notes": metadata.get("notes") or [],
                "sources": metadata.get("sources") or [],
                "language": metadata.get("language") or {},
                "message_id": message_id,
                "reply_id": assistant["conversation_id"],
                "client_message_id": client_message_id,
                "queued": False,
                "replayed": True,
            }
            return result
        if self.db.query_one(
            "SELECT 1 FROM sleep_pending_messages WHERE record_id = ?", (message_id,),
        ):
            return {
                "reply": "消息已进入待处理队列。",
                "trust_state": "UNKNOWN",
                "memories_written": [],
                "model": None,
                "fallback": False,
                "notes": [],
                "sources": [],
                "language": {},
                "message_id": message_id,
                "reply_id": None,
                "client_message_id": client_message_id,
                "queued": True,
                "replayed": True,
            }
        return None

    def resume_pending(self, message: dict[str, Any]) -> bool:
        message_id = message["record_id"]
        if self.db.query_one(
            "SELECT 1 FROM conversation_records WHERE role = 'assistant' "
            "AND json_extract(metadata, '$.reply_to') = ?", (message_id,),
        ):
            return True
        user_record = self.db.query_one(
            "SELECT metadata FROM conversation_records WHERE conversation_id = ?", (message_id,),
        )
        if user_record is None:
            self._record("user", message["text"], {"session_id": message["conversation_id"]},
                         record_id=message_id)
        result = self._reply(
            message["text"], message["priority"], message["conversation_id"],
            message.get("correction_target"), message_id,
        )
        if result.get("queued"):
            return False
        if user_record is not None:
            result["client_message_id"] = json_loads(user_record["metadata"], {}).get("client_message_id")
        if self.on_resumed_reply is not None:
            self.on_resumed_reply(message["text"], result, message["conversation_id"])
        return True

    def _reply(
        self, text: str, priority: str, conversation_id: str, correction_target: str | None,
        message_id: str | None = None, *, model_result: dict[str, Any] | None = None,
        cache_key: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        result = (
            dict(model_result) if model_result is not None else self.elysia.chat(
                text, priority=priority, conversation_id=conversation_id,
                correction_target=correction_target, message_id=message_id,
            )
        )
        result["message_id"] = message_id
        if result.get("queued"):
            note = result.get("reply") or "消息已进入待处理队列。"
            self.notifications.push(note, priority)
        else:
            if cache_key is not None:
                self._client_message_results[cache_key] = dict(result)
            result["reply_id"] = self._record(
                "assistant", result.get("reply", ""),
                {
                    "session_id": conversation_id,
                    "reply_to": message_id,
                    "trust_state": result.get("trust_state"),
                    "model": result.get("model"),
                    "fallback": result.get("fallback"),
                    "notes": result.get("notes", []),
                    "sources": result.get("sources", []),
                    "memory_ids": [item["id"] for item in result.get("memories_written", [])],
                    "memories_written": result.get("memories_written", []),
                    "language": result.get("language", {}),
                    **({"turn_trace": result["turn_trace"]} if result.get("turn_trace") is not None else {}),
                },
            )
            if cache_key is not None:
                self._client_message_results.pop(cache_key, None)
        return result

    def record_proactive(self, message: str, conversation_id: str = "default") -> str | None:
        """把她主动说的话记入对话历史：前端离线时，下次连上也能在历史里看到。"""
        return self._record(
            "assistant", message,
            {"session_id": conversation_id, "proactive": True},
        )

    def record_display_turn(self, text: str, result: dict[str, Any]) -> tuple[str | None, str | None]:
        with self.db.transaction():
            metadata = {"session_id": "default", "display_only": True}
            message_id = self._record("user", text, metadata)
            reply_id = self._record("assistant", result["reply"], {
                **metadata, "reply_to": message_id,
                **{key: result.get(key) for key in ("model", "fallback", "notes", "sources")},
            })
        return message_id, reply_id

    def display_history(self, conversation_id: str, limit: int,
                        client_message_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT c.conversation_id, c.role, c.content, c.metadata, c.created_at, "
            "COALESCE(json_extract(c.metadata, '$.client_message_id'), "
            "json_extract(p.metadata, '$.client_message_id')) AS client_message_id "
            "FROM conversation_records c LEFT JOIN conversation_records p "
            "ON p.conversation_id = json_extract(c.metadata, '$.reply_to') "
            "AND c.role = 'assistant' AND p.role = 'user' "
            "AND COALESCE(json_extract(p.metadata, '$.session_id'), 'default') = ? "
            "LEFT JOIN sleep_pending_messages q ON c.conversation_id = q.record_id "
            "WHERE COALESCE(json_extract(c.metadata, '$.session_id'), 'default') = ? "
            "AND c.role IN ('user', 'assistant') AND (q.record_id IS NULL OR p.conversation_id IS NOT NULL) "
            "AND (? IS NULL OR COALESCE(json_extract(c.metadata, '$.client_message_id'), "
            "json_extract(p.metadata, '$.client_message_id')) = ?) "
            "ORDER BY COALESCE(p.rowid, c.rowid) DESC, c.rowid DESC LIMIT ?",
            (conversation_id, conversation_id, client_message_id, client_message_id, limit),
        )
        items = []
        for row in reversed(rows):
            metadata = json_loads(row["metadata"], {})
            items.append({
                "id": row["conversation_id"], "role": row["role"], "text": row["content"],
                "ts": row["created_at"], "conversation_id": conversation_id,
                "client_message_id": row["client_message_id"] or metadata.get("client_message_id"),
                "trust_state": metadata.get("trust_state"), "model": metadata.get("model"),
                "fallback": bool(metadata.get("fallback")),
                "notes": metadata.get("notes") or [], "sources": metadata.get("sources") or [],
            })
        return items

    def _record(self, role: str, content: str, metadata: dict | None = None, *,
                record_id: str | None = None) -> str | None:
        if not content and not (role == "user" and metadata and metadata.get("quoted_message") is not None):
            return
        message_id = record_id or new_id("conv")
        self.db.execute(
            """
            INSERT INTO conversation_records
            (conversation_id, role, content, metadata, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                message_id, role, content,
                json_dumps(metadata or {}), now_iso(timespec="microseconds"),
            ),
        )
        return message_id

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM conversation_records WHERE role <> 'bridge_trace' ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return [
            {
                "role": row["role"],
                "content": row["content"],
                "metadata": json_loads(row["metadata"], {}),
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]


class ProactiveCommunication:
    def __init__(self, elysia: Any, notifications: NotificationManager) -> None:
        self.elysia = elysia
        self.notifications = notifications

    def maybe_speak(self) -> str | None:
        message = self.elysia.proactive_message()
        if message:
            self.notifications.push(message, "proactive")
        return message

    def share(self, kind: str, message: str) -> str | None:
        """分享一条指定内容；被权限闸抑制时返回 None（审计里仍有记录）。"""
        shared = self.elysia.share_proactive(kind, message)
        if shared:
            self.notifications.push(shared, "proactive")
        return shared


@dataclass
class TextInterface:
    """极简终端渲染，真正的输入循环在 main.py。"""

    name: str = "爱莉希雅"

    def render(self, result: dict[str, Any]) -> str:
        reply = result.get("reply", "")
        trust = result.get("trust_state", "UNKNOWN")
        model = result.get("model", "unknown")
        fallback = "（降级）" if result.get("fallback") else ""
        return f"{self.name}> {reply}\n[可信状态：{trust} | 模型：{model}{fallback}]"
