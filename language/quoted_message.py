"""Private-chat quote data and fixed replies shared by the bridge and backend."""
import re

QUOTE_LIMIT = 1200
QUOTE_MISSING = "你引用的那条我没取到，能告诉我是哪一句吗？"
QUOTE_UNVERIFIED = "我能看到你引用了一条消息，但无法核实是哪一句。你能告诉我是哪一句吗？"
QUOTE_TIME_UNKNOWN = "我能核实你引用的是自己的提问，但无法核实它的发送时间。你想查哪一段时间？"
QUOTE_QUESTION_INCOMPLETE = "我能核实你引用的是自己的提问，但只能看到一部分。你能把完整问题再说一遍吗？"
UNSUPPORTED = "这类消息我暂时看不了。"
UNSUPPORTED_TYPES = {
    "record": "语音", "file": "文件", "video": "视频", "image": "图片",
    "unknown": "其他类型的消息",
}
_SEGMENT = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,23}\Z")
_SHORT_REFERENCE = re.compile(r"(?:这里|这儿|这个|这句(?:话)?|这条(?:消息)?|这段|此处)[。！？!?.\s]*\Z")


def is_short_reference(text):
    return bool(_SHORT_REFERENCE.fullmatch(text.strip()))


def quote_retrieval_intent(text, quote):
    if not is_short_reference(text) or not quote or quote.get("status") != "found":
        return None
    # The text is only a search clue. Limit the influence of assistant wording.
    limit = 400 if quote["sender"] == "user" else 200
    return quote["text"][:limit]


def segment_types(parts):
    return [name if isinstance(name, str) and _SEGMENT.fullmatch(name) else "unknown"
            for part in parts[:32]
            for name in [part.get("type") if isinstance(part, dict) else None]]


def quote_data(value):
    if not isinstance(value, dict):
        raise ValueError("invalid quote")
    status = value.get("status")
    if status in ("unavailable", "unverified"):
        return {"status": status}
    text, sender = value.get("text"), value.get("sender")
    if status != "found" or sender not in ("user", "assistant") or not isinstance(text, str) or not text.strip():
        raise ValueError("invalid quote")
    result = {"status": "found", "sender": sender, "text": text[:QUOTE_LIMIT],
              "truncated": len(text) > QUOTE_LIMIT or value.get("truncated") is True}
    sent_at = value.get("sent_at")
    if type(sent_at) in (int, float) and 0 < sent_at < 253402300799:
        result["sent_at"] = sent_at
    message_id = value.get("message_id")
    if isinstance(message_id, str) and re.fullmatch(r"-?[0-9]{1,20}", message_id):
        result["message_id"] = message_id
    return result
