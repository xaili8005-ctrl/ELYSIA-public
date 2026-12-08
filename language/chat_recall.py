"""Session-bound transcript queries. No memory writes or remote calls."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from language.quoted_message import is_short_reference

try:
    SHANGHAI = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    # Windows may not ship IANA data. Contemporary Shanghai has no DST.
    SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")


@dataclass(frozen=True)
class ChatRecallConfig:
    excerpt_limit: int = 10
    excerpt_chars: int = 300
    periods: dict[str, tuple[int, int]] = field(default_factory=lambda: {
        "凌晨": (0, 6), "早上": (6, 11), "中午": (11, 14),
        "下午": (14, 18), "晚上": (18, 24),
    })
    last_night: tuple[int, int] = (18, 28)


TIME_WORD = re.compile(r"昨晚|昨天|前天|今天|上周[一二三四五六日天]?")
CHAT_ACTION = re.compile(
    r"聊(?:过|了|什么|啥|几句|哪些|内容|记录)|"
    r"说(?:过|了|话|什么)|(?:给你|跟你|和你|对你|向你).{0,8}说|告诉|发.{0,4}(?:消息|信息)"
)
QUESTION_END = re.compile(r"(?:了没|过没|没|吗|么|吧|呢)[。？！!?\s]*$")
RECALL_WORD = re.compile(r"记不记得|还记得|你记得|记得吗|记得没|上一条|上一句|刚才.{0,8}(?:说|发)")
TRANSCRIPT_WORD = re.compile(
    r"聊天(?:记录|历史)|(?:我们|我).{0,6}聊(?:过|了|什么|啥|内容)|"
    r"我.{0,6}(?:说过|说了|告诉过你)"
)


def is_time_recall(text: str) -> bool:
    return bool(TIME_WORD.search(text) and CHAT_ACTION.search(text) and (
        QUESTION_END.search(text) or re.search(r"什么|啥|是否|有没有|有无|说没说|聊没聊|聊过没|[？?]", text)
    ))


def is_transcript_recall(text: str) -> bool:
    transcript = bool(TRANSCRIPT_WORD.search(text)) and bool(
        QUESTION_END.search(text) or re.search(r"什么|啥|是否|有没有|有无|说没说|聊没聊|聊过没|[？?]", text)
    )
    return is_time_recall(text) or transcript


def is_recall_question(text: str) -> bool:
    return is_transcript_recall(text) or bool(RECALL_WORD.search(text) and (
        QUESTION_END.search(text) or re.search(r"什么|啥|记不记得|还记得|你记得|[？?]", text)
    ))


GROUP_HISTORY_UNAVAILABLE = "我在私聊里查不到群聊历史，所以没法核实你问的那段群聊。"
GROUP_MEMORY_UNAVAILABLE = "我没有保存逐字群聊记录，也没有记下与这件事相关的群内重点记忆。"
_GROUP_SCOPE = re.compile(r"群聊|群里|群内|群中|群消息|群记录|群历史|QQ群")
_GROUP_QUESTION_WORD = re.compile(
    r"什么|啥|哪些|哪[件天位个次种条]|怎么|怎样|如何|为何|是否|有没有|有无|"
    r"多少|几点|几时|几次|谁|何时|能否|能不能|可不可以|[？?]"
)
_GROUP_HISTORY = re.compile(
    r"(?:群聊|聊天|群里|群内).{0,6}(?:历史|记录)|群(?:消息|历史|记录)|"
    r"(?:发生|发|讲|讨论|说|聊)了(?:什么|啥|哪些)|聊过|说过|回顾|回放"
)


def is_group_history_question(text: str) -> bool:
    if not _GROUP_SCOPE.search(text):
        return False
    return bool(is_transcript_recall(text) or (_GROUP_HISTORY.search(text) and (
        QUESTION_END.search(text) or re.search(r"什么|啥|哪些|怎么|是否|有没有|[？?]|查|看|回顾|回放", text)
    )))


def is_group_transcript_request(text: str) -> bool:
    return bool(_GROUP_SCOPE.search(text) and re.search(
        r"逐字|原文|原话|流水|聊天记录|群记录|群聊历史|消息历史|历史消息|回放|"
        r"(?:查|看|翻|导出|截图|转发).{0,12}群(?:里|内|聊)?.{0,8}(?:消息|记录)",
        text,
    ))


def group_memory_question(text: str) -> bool:
    return bool(
        _GROUP_SCOPE.search(text)
        and not is_group_transcript_request(text)
        and (is_recall_question(text) or QUESTION_END.search(text) or _GROUP_QUESTION_WORD.search(text))
    )


def group_recall_query(text: str, quote: dict | None = None) -> str:
    if group_memory_question(text) or is_group_transcript_request(text):
        return text
    if (quote and quote.get("status") == "found" and quote.get("sender") == "user"
            and not quote.get("truncated") and is_short_reference(text)):
        quoted = quote.get("text", "")
        if group_memory_question(quoted) or is_group_transcript_request(quoted):
            return quoted
    return ""


def stamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("transcript timestamp must include timezone")
    return parsed


def time_range(text: str, reference: datetime, config: ChatRecallConfig, *,
               quoted_evening: bool = False) -> tuple[datetime, datetime]:
    if reference.tzinfo is None:
        raise ValueError("reference must include timezone")
    day = reference.astimezone(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
    match = TIME_WORD.search(text)
    if match is None:
        raise ValueError("unsupported time expression")
    word = match[0]
    if word == "昨晚" or (quoted_evening and text[match.start():].startswith("昨天晚上")):
        base = day - timedelta(days=1)
        return tuple(base + timedelta(hours=h) for h in config.last_night)
    if word.startswith("上周"):
        base = day - timedelta(days=day.weekday() + 7)
        if word == "上周":
            return base, base + timedelta(days=7)
        base += timedelta(days="一二三四五六日".index(word[-1].replace("天", "日")))
    else:
        base = day - timedelta(days={"前天": 2, "昨天": 1, "今天": 0}[word])
    period = next((value for name, value in config.periods.items() if name in text), (0, 24))
    return tuple(base + timedelta(hours=h) for h in period)


class ChatHistoryQuery:
    def __init__(self, db, config: ChatRecallConfig | None = None):
        self.db = db
        self.config = config or ChatRecallConfig()
        if self.config.excerpt_limit < 0 or self.config.excerpt_chars < 1:
            raise ValueError("invalid excerpt limits")

    def query(self, session_id: str, start: datetime, end: datetime, *, before_rowid: int | None = None) -> dict:
        if not session_id or start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("invalid session or time range")
        if session_id.startswith("qq:group:"):
            raise ValueError("group transcript recall requires member-scoped persistence")
        lo, hi = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        from_where = (
            "FROM conversation_records c LEFT JOIN conversation_records p "
            "ON p.conversation_id = json_extract(c.metadata, '$.reply_to') "
            "AND c.role = 'assistant' AND p.role = 'user' "
            "AND COALESCE(json_extract(p.metadata, '$.session_id'), 'default') = ? "
            "WHERE COALESCE(json_extract(c.metadata, '$.session_id'), 'default') = ? "
            "AND c.role IN ('user', 'assistant') "
            "AND COALESCE(json_extract(c.metadata, '$.display_only'), 0) = 0 "
            "AND (? IS NULL OR COALESCE(p.rowid, c.rowid) < ?) "
            "AND julianday(c.created_at) >= julianday(?) "
            "AND julianday(c.created_at) < julianday(?)"
        )
        params = (session_id, session_id, before_rowid, before_rowid, lo.isoformat(), hi.isoformat())
        counts = self.db.query_one(
            "SELECT SUM(CASE WHEN c.role = 'user' THEN 1 ELSE 0 END) AS user_count, "
            "SUM(CASE WHEN c.role = 'assistant' THEN 1 ELSE 0 END) AS assistant_count, "
            "COUNT(*) AS total_count " + from_where,
            params,
        )
        first = self.db.query_one(
            "SELECT c.created_at " + from_where + " ORDER BY julianday(c.created_at), c.rowid LIMIT 1",
            params,
        )
        last = self.db.query_one(
            "SELECT c.created_at " + from_where + " ORDER BY julianday(c.created_at) DESC, c.rowid DESC LIMIT 1",
            params,
        )
        rows = self.db.query(
            "SELECT c.role, c.content, c.created_at " + from_where
            + " ORDER BY julianday(c.created_at), c.rowid LIMIT ?",
            (*params, self.config.excerpt_limit),
        )
        user_count = int(counts['user_count'] or 0) if counts else 0
        assistant_count = int(counts['assistant_count'] or 0) if counts else 0
        total_count = int(counts['total_count'] or 0) if counts else 0
        excerpts = [{"role": row['role'], "time": stamp(row['created_at']).astimezone(SHANGHAI).isoformat(),
                     "text": row['content'][:self.config.excerpt_chars],
                     "text_truncated": len(row['content']) > self.config.excerpt_chars}
                    for row in rows]
        return {
            "source": "来自聊天库按时间查询，不是记忆检索", "queried": True,
            "start": start.astimezone(SHANGHAI).isoformat(),
            "end_exclusive": end.astimezone(SHANGHAI).isoformat(),
            "user_count": user_count, "assistant_count": assistant_count,
            "first": stamp(first['created_at']).astimezone(SHANGHAI).isoformat() if first else None,
            "last": stamp(last['created_at']).astimezone(SHANGHAI).isoformat() if last else None,
            "excerpts": excerpts,
            "truncated": total_count > len(excerpts) or any(e['text_truncated'] for e in excerpts),
        }


def factual_reply(result: dict, text: str) -> str:
    def local(value):
        when = stamp(value).astimezone(SHANGHAI)
        clock = when.strftime("%H:%M:%S" if when.second else "%H:%M")
        return f"{when.month}月{when.day}日 {clock}"
    window = f"北京时间 {local(result['start'])} 至 {local(result['end_exclusive'])}（不含结束时刻）"
    if result['user_count'] + result['assistant_count'] == 0:
        return f"查了当前会话的聊天库，{window}，那段时间没有记录。这不代表其他会话也没有。"
    answer = (f"查了当前会话的聊天库，{window}，有你发的 {result['user_count']} 条消息、"
              f"我的 {result['assistant_count']} 条回复。首条是 {local(result['first'])}，"
              f"末条是 {local(result['last'])}。")
    if re.search(r"什么|啥", text):
        for excerpt in result['excerpts']:
            who = "你" if excerpt['role'] == 'user' else "我"
            answer += f"\n{local(excerpt['time'])} {who}：「{excerpt['text']}」"
        if result['truncated']:
            answer += "\n摘录已截断，不是该时段的全部原文。"
    return answer


ABSENCE = re.compile(r"没有.{0,12}(?:记录|可查|聊过)|没(?:有)?聊过|没.{0,6}说过话|无.{0,4}记录|未.{0,6}(?:聊过|记录)|没有.{0,6}说过话|(?:没有|没|未)(?:找到|查到|查出|保存|留下).{0,8}记录")
QUERY_NOT_VERIFIED = "我无法核实这个时段的聊天记录。你可以告诉我想核对的具体时间。"


def guard_reply(reply: str, context, *, group_memory_recall: bool = False) -> str:
    result = context.chat_recall
    if result and result.get('queried'):
        return factual_reply(result, context.recall_query_text or context.request.text)
    if result is not None:
        return QUERY_NOT_VERIFIED
    if not group_memory_recall and is_recall_question(context.request.text) and ABSENCE.search(reply):
        return QUERY_NOT_VERIFIED
    return reply
