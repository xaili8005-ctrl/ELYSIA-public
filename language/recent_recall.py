"""Resolve narrow transcript lookups against the current conversation snapshot."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from language.contracts import LanguageAnalysis, LanguageClaim, RecentRecall, TurnContext

_PREVIOUS = re.compile(
    r"(?P<speaker>我|你)(?:刚才|刚刚)(?:发给(?:我|你)|发了?|说了?)"
    r"(?:的)?(?:这|那)?(?:(?P<count>[一二两三四五六七八九十]|[1-9][0-9]?)个字|几个字|一句话)?"
    r"\s*(?:是)?(?:什么(?:话)?|啥)"
)
_MESSAGE = re.compile(
    r"(?P<speaker>我|你)(?:发的|说的|的)?上一(?P<unit>条|句)(?:消息)?(?:说的|发的)?(?:是)?(?:什么|啥)"
)
_FIRST = re.compile(
    r"(?:这轮|本轮|这次对话里)?(?P<speaker>我|你)(?:最先|第一(?P<unit>句))"
    r"(?:说(?:了|的)?|发(?:了|的)?)?(?:是)?(?:什么|啥)"
)
_REPEAT = re.compile(
    r"(?:请)?(?:读|重读|复述|重复)(?:一下)?(?P<speaker>我|你)"
    r"(?:刚才说的|的)?上一(?P<unit>条|句)(?:消息)?"
)
_REPEAT_RECENT = re.compile(r"(?:请)?(?:复述|重复)(?:一下)?(?P<speaker>我|你)刚(?:才|刚)(?:说|发)的话")
_VERBATIM_SUFFIX = re.compile(r"[，,。？！!?]\s*(?:请)?(?:引用|复述)原话$")
_RECENT_WINDOW = timedelta(minutes=30)
_COUNTS = dict(zip("一二三四五六七八九十", range(1, 11))) | {"两": 2}
_SENTENCE_END = re.compile(r"""[。！？!?；;]+[”’」』）】"']*|\.(?=\s|$)|\r?\n+""")
_WHICH_LINE = "你想让我复述你上一条消息，还是我上一条回复？"
_WHICH_FIRST = "你是问刚才先说了什么，还是想让我建议接下来先说什么？"
_AMBIGUOUS_DATA = {
    "读前句": _WHICH_LINE, "复述前句": _WHICH_LINE,
    "我先说啥": _WHICH_FIRST, "我先说什么": _WHICH_FIRST,
}


def _timestamp(value: str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _within_recent_window(created_at: str, reference_at: str | None) -> bool:
    try:
        elapsed = _timestamp(reference_at) - _timestamp(created_at)
    except (ValueError, TypeError, OverflowError):
        return False
    return timedelta() <= elapsed <= _RECENT_WINDOW


def _sentence(content: str, earliest: bool) -> str:
    parts = []
    start = 0
    for boundary in _SENTENCE_END.finditer(content):
        part = content[start:boundary.end()].strip()
        if part:
            parts.append(part)
        start = boundary.end()
    remainder = content[start:].strip()
    if remainder:
        parts.append(remainder)
    return parts[0 if earliest else -1] if parts else ""


def recent_recall_analysis(context: TurnContext) -> LanguageAnalysis | None:
    text = context.request.text
    normalized = text.strip().rstrip("。？！!?").strip()
    normalized = _VERBATIM_SUFFIX.sub("", normalized).strip()
    recent = _PREVIOUS.fullmatch(normalized) or _REPEAT_RECENT.fullmatch(normalized)
    match = recent or _MESSAGE.fullmatch(normalized) or _REPEAT.fullmatch(normalized)
    first = _FIRST.fullmatch(normalized)
    target = match or first
    fields = target.groupdict() if target else {}
    count_text = fields.get("count")
    count = (_COUNTS[count_text] if count_text in _COUNTS else int(count_text)) if count_text else None
    history = context.history
    role = "user" if target and target["speaker"] == "我" else "assistant"
    earliest = first is not None
    followup = False
    if (len(history) >= 2 and history[-2].role == "user" and history[-1].role == "assistant"):
        previous_request = history[-2].content.strip().rstrip("。？！!?").strip()
        clarification = _AMBIGUOUS_DATA.get(previous_request)
        if clarification == history[-1].content:
            if clarification == _WHICH_LINE and normalized in {"我的", "你的", "前者", "后者"}:
                role = "user" if normalized in {"我的", "前者"} else "assistant"
                followup = True
            elif clarification == _WHICH_FIRST and normalized in {"前者", "刚才先说的"}:
                role, earliest, followup = "user", True, True
        if followup:
            history = history[:-2]
    if target is None and not followup:
        question = _AMBIGUOUS_DATA.get(normalized)
        if question is None:
            return None
        recall = RecentRecall(question, needs_clarification=True)
    else:
        candidates = [item for item in history if item.role == role]
        if recent or (target and "刚才" in normalized):
            candidates = [item for item in candidates if _within_recent_window(item.created_at, context.reference_at)]
        if count is not None:
            candidates = [item for item in candidates if item.content_truncated
                          or sum(character.isalnum() for character in item.content) == count]
        if not context.history_available or not candidates or (earliest and context.history_truncated):
            if count is not None:
                recall = RecentRecall(f"我在刚才的会话里找不到可确认的 {count} 字原话。你能告诉我它大概在哪一轮吗？")
            else:
                recall = RecentRecall("我这里没有足够的本会话记录来确定是哪一条。你能告诉我它大概在哪一轮吗？")
        elif count is not None and len(candidates) > 1:
            recall = RecentRecall(f"刚才有不止一条可能是 {count} 个字。你指的是哪一轮？", needs_clarification=True)
        else:
            message = candidates[0 if earliest else -1]
            if message.content_truncated:
                recall = RecentRecall("这条消息的原文没有完整载入，我现在只能看到其中一部分。")
            else:
                name = "你" if role == "user" else "我"
                sentence = fields.get("unit") == "句"
                if count is not None:
                    when = f"刚才说的 {count} 个字是"
                else:
                    when = "在这次会话里最先说的是" if earliest else "刚才那条是" if followup else "上一句是" if sentence else "上一条是"
                quote = _sentence(message.content, earliest) if sentence else message.content
                recall = RecentRecall(f"{name}{when}「{quote}」", message=message, quote=quote)
    return LanguageAnalysis(
        context.request, (LanguageClaim(text, text, 0, len(text), kind="question"),),
        is_question=True, understanding=text, retrieval_query=text,
        clarifications=(recall.reply,) if recall.needs_clarification else (),
        provider="local-history", refers_to_memory=True, recent_recall=recall,
    )
