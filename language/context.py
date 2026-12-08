"""基于现有对话表提供本轮上下文，不建立第二套历史存储。

conversation_records.conversation_id 是记录 ID；会话 ID 在 metadata.session_id。
reply_to 关联助手回复与用户消息，用于正确恢复睡眠期间排队的多轮对话。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from core.utils import json_loads
from language.contracts import TurnContext, TurnMessage, TurnRequest
from storage.database import Database
from language.chat_recall import ChatHistoryQuery, group_recall_query, is_time_recall, time_range, stamp
from language.quoted_message import UNSUPPORTED_TYPES, is_short_reference
from core.utils import now


class ConversationContextProvider:
    def __init__(self, db: Database, *, history_limit: int | None = None, max_chars: int = 12000, recall_config=None) -> None:
        import os
        if history_limit is not None:
            resolved_limit = history_limit
        else:
            raw_limit = os.getenv("DH_HISTORY_LIMIT", "").strip()
            try:
                resolved_limit = int(raw_limit) if raw_limit else 6
            except ValueError:
                resolved_limit = 6
        self.db = db
        self.history_limit = max(1, resolved_limit)
        self.max_chars = max(1, max_chars)
        self.chat_history = ChatHistoryQuery(db, recall_config)

    def build(self, request: TurnRequest) -> TurnContext:
        anchor = None
        reference_at = None
        quoted_message = None
        if request.message_id is not None:
            row = self.db.query_one(
                "SELECT rowid, role, content, created_at, metadata FROM conversation_records "
                "WHERE conversation_id = ? "
                "AND COALESCE(json_extract(metadata, '$.session_id'), 'default') = ?",
                (request.message_id, request.conversation_id),
            )
            if row is None or row["role"] != "user" or row["content"] != request.text:
                raise ValueError("invalid_turn_anchor")
            anchor = row["rowid"]
            reference_at = row["created_at"]
            quoted_message = json_loads(row["metadata"], {}).get("quoted_message")
        # 用户消息以其 rowid 排序；已恢复的回复按对应用户消息排序。
        # 这样第二条排队消息能看到第一条的回复，第一条看不到后来输入。
        rows = self.db.query(
            "SELECT c.conversation_id, c.role, c.content, c.created_at, c.metadata "
            "FROM conversation_records c LEFT JOIN conversation_records p "
            "ON p.conversation_id = json_extract(c.metadata, '$.reply_to') "
            "AND c.role = 'assistant' AND p.role = 'user' "
            "AND COALESCE(json_extract(p.metadata, '$.session_id'), 'default') = ? "
            "WHERE COALESCE(json_extract(c.metadata, '$.session_id'), 'default') = ? "
            "AND c.role IN ('user', 'assistant') "
            "AND COALESCE(json_extract(c.metadata, '$.display_only'), 0) = 0 "
            "AND (? IS NULL OR COALESCE(p.rowid, c.rowid) < ?) "
            "ORDER BY COALESCE(p.rowid, c.rowid) DESC, c.rowid DESC LIMIT ?",
            (request.conversation_id, request.conversation_id,
             anchor, anchor, self.history_limit + 1),
        )
        truncated = len(rows) > self.history_limit
        remaining = self.max_chars
        history = []
        for row in rows[:self.history_limit]:
            if remaining <= 0:
                truncated = True
                break
            metadata = json_loads(row["metadata"], {})
            ids = metadata.get("memory_ids", [])
            quote = metadata.get("quoted_message")
            item = TurnMessage(
                row["conversation_id"], row["role"], row["content"], row["created_at"],
                tuple(value for value in ids if isinstance(value, str)) if isinstance(ids, list) else (),
                quote_status=quote.get("status") if isinstance(quote, dict) else None,
            )
            if len(item.content) > remaining:
                item = replace(item, content=item.content[:remaining], content_truncated=True)
                truncated = True
            remaining -= len(item.content)
            history.append(item)
        recall = None
        query_attempted = False
        recall_text = request.text
        skip_private_recall = request.allow_group_memory_recall and bool(group_recall_query(request.text, quoted_message))
        from_quote = bool(not skip_private_recall and request.conversation_id.startswith("qq:private:")
                          and is_short_reference(request.text)
                          and quoted_message and quoted_message.get("status") == "found"
                          and quoted_message.get("sender") == "user"
                          and is_time_recall(quoted_message["text"]))
        if from_quote:
            recall_text = quoted_message["text"]
        if from_quote and quoted_message.get("truncated"):
            recall = {"queried": False, "error": "quote_question_incomplete"}
        elif not skip_private_recall and (from_quote or is_time_recall(request.text)):
            try:
                reference = stamp(reference_at) if reference_at else now()
                if from_quote:
                    sent_at = quoted_message.get("sent_at")
                    if sent_at is None or sent_at > reference.timestamp():
                        raise ValueError("quote timestamp unavailable")
                    reference = datetime.fromtimestamp(sent_at, timezone.utc)
                # The quoted evening uses the agreed cross-midnight window.
                start, end = time_range(recall_text, reference, self.chat_history.config, quoted_evening=from_quote)
                # A query cannot establish facts about messages later than this turn.
                end = min(end, reference)
                query_attempted = True
                result = self.chat_history.query(request.conversation_id, start, end, before_rowid=anchor)
                if (result.get("queried") is not True or stamp(result["start"]) != start
                        or stamp(result["end_exclusive"]) != end
                        or any(type(result[key]) is not int or result[key] < 0
                               for key in ("user_count", "assistant_count"))):
                    raise ValueError("query result does not match the requested range")
                recall = result
            except Exception:
                recall = {"queried": False, "error": ("quote_time_unavailable" if from_quote and not query_attempted
                                                       else "chat_history_unavailable")}
        return TurnContext(request, tuple(reversed(history)), truncated, reference_at=reference_at,
                           chat_recall=recall, quoted_message=quoted_message, recall_from_quote=from_quote,
                           recall_query_text=recall_text if from_quote else None, chat_query_attempted=query_attempted,
                           private_events=self._private_events(request, anchor, reference_at))

    def _private_events(self, request, anchor, reference_at):
        if not request.conversation_id.startswith("qq:private:"):
            return ()
        reference = reference_at or now().isoformat()
        rows = self.db.query(
            "SELECT conversation_id, metadata, created_at FROM conversation_records "
            "WHERE role = 'private_event' AND json_extract(metadata, '$.session_id') = ? "
            "AND (? IS NULL OR rowid < ?) "
            "AND julianday(created_at) BETWEEN julianday(?, '-30 minutes') AND julianday(?) "
            "ORDER BY rowid DESC LIMIT 3",
            (request.conversation_id, anchor, anchor, reference, reference),
        )
        events = []
        for row in reversed(rows):
            metadata = json_loads(row["metadata"], {})
            labels = [UNSUPPORTED_TYPES[value] for value in metadata.get("unsupported_types", [])
                      if value in UNSUPPORTED_TYPES]
            if labels:
                content = (f"用户发来一条{labels[0]}，未能读取。" if len(labels) == 1
                           else f"用户发来一条含有{'、'.join(labels)}的消息，未能读取。")
                events.append(TurnMessage(row["conversation_id"], "private_event", content, row["created_at"]))
        return tuple(events)
