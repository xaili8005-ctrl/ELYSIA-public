"""Content-free evidence for one reply and its input selection."""
import re
import time

TRACE_RETENTION_SECONDS = 7 * 24 * 60 * 60
trace_timestamp = time.time


def empty_trace(quote=None):
    return {"at": trace_timestamp(), "history_ids": [], "history_truncated": False,
            "memory_hits": [], "has_quote": quote is not None,
            "quote_found": bool(quote and quote.get("status") == "found"), "model_called": False,
            "recall_from_quote": False, "chat_query_attempted": False, "chat_query_succeeded": False,
            "chat_query_result_count": None, "reply_guard_rewritten": False,
            "candidate_count": 0, "would_filter_at_0_18": 0}


_RECORD = re.compile(r"聊天(?:记录|库)?|会话|消息|记录|原话|那条|这条|那句|这句|聊过|说过话")
_NEGATIVE_VERDICT = re.compile(
    r"没有|不存在|缺失|不在|已丢|没(?:聊|查|说|留|看|找|存|法)|"
    r"未(?:查|存|留|见|匹配)|无(?:法|从|可|记录)|不能(?:查|看|确认|核实)|不(?:能|可)见|"
    r"(?:查|看|找|检索|搜)(?:不|未)(?:到|见|出)|(?:查|看|找)无"
)
_PROOF = r"依据|根据|证据|凭据|佐证"
_LACK_OF_PROOF = re.compile(
    rf"(?:没(?:有)?|毫无|并无|全无|缺(?:少|乏)|不具备)(?:任何|一点|丝毫|一丁点儿?)?(?:的)?(?:{_PROOF})"
    rf"|(?:{_PROOF})(?:一概)?(?:全无|完全没有|不存在)"
)
_SELF = re.compile(r"我|自己|刚才那段|那句(?:话)?|这句(?:话)?")
_ORIGIN = re.compile(r"凭空|随口|擅自|胡乱|瞎|捏造|虚构|杜撰|幻觉")
_ORIGIN_ACTION = re.compile(r"编(?:的|造|出|了)?|说|加|安|添|讲|推|猜|写|设|补|接")
_DIAGNOSIS = re.compile(r"记错|误记|搞混|弄混|猜错|幻觉|捏造|杜撰|胡编|乱编|编造|虚构")
_CAUSE = re.compile(r"因为|原因[是在]|导致|所以才|由于")
_MECHANISM = re.compile(r"记忆|检索|上下文|引用|模型")
_FAULT = re.compile(r"错|丢|失|混|漏|未|没有")
_NEGATED_DIAGNOSIS = re.compile(r"(?:而不是|而非|并非|不是|不会|不能|不应|并未|没有)(?:要|再|去)?\s*\Z")
_MISATTRIBUTION = re.compile(
    r"(?:你|您)(?:刚才|先前|之前|最先|先|最早|一开始|刚刚)?(?:跟我|向我|给我)?"
    r"(?:提到|提的|提了|说过|说了|说的|提供|告诉我|问.{0,35}提到)"
)
_TITLE = re.compile(r"《([^《》]{1,80})》")
_SAFE_REPLY = "刚才那段接得不对。你告诉我想从哪一句接着，我会按那个位置继续。"
_CLAUSES = re.compile(r"[。！？!？；;\n]+")


def _requires_evidence(reply, record_context):
    """Identify a verdict by its subject, predicate and asserted relationship."""
    for clause in _CLAUSES.split(reply):
        if (_RECORD.search(clause) or record_context) and _NEGATIVE_VERDICT.search(clause):
            return "record"
        if _LACK_OF_PROOF.search(clause):
            return "cause"
        if _asserts_any(_ORIGIN, clause) and _ORIGIN_ACTION.search(clause):
            return "cause"
        if _asserts_any(_DIAGNOSIS, clause) and (_SELF.search(clause) or record_context):
            return "cause"
        if _CAUSE.search(clause) and _MECHANISM.search(clause) and _FAULT.search(clause):
            return "cause"
    return None


def _asserts_any(predicate, clause):
    return any(not _NEGATED_DIAGNOSIS.search(clause[:match.start()]) for match in predicate.finditer(clause))


def _verified_reply(quote, subject):
    verified = ""
    if quote and quote.get("status") == "found":
        sender = "我" if quote["sender"] == "assistant" else "你"
        label = "引用片段（已截断）" if quote.get("truncated") else "原话"
        verified = f"我能核实，引用的是{sender}之前说的话。{label}：\n> " + quote["text"].replace("\n", "\n> ") + "\n\n"
    unknown = ("我无法核实你问的聊天记录。" if subject == "record"
               else "我无法核实当时为什么会这样回答。")
    return verified + unknown


def guard_grounding(reply, user_text, history, quote=None):
    # Queries with a verified answer use the local factual renderer before reaching
    # this guard. Quote presence alone cannot support an absence or a diagnosis.
    from language.chat_recall import is_recall_question

    quoted_recall = bool(quote and quote.get("status") == "found" and quote.get("sender") == "user"
                         and is_recall_question(quote["text"]))
    claim = _requires_evidence(reply, is_recall_question(user_text) or quoted_recall)
    if claim:
        return _verified_reply(quote, claim)
    users = [user_text, *(item.content for item in history if item.role == "user")]
    assistants = [item.content for item in history if item.role == "assistant"]
    if quote and quote.get("status") == "found":
        (users if quote["sender"] == "user" else assistants).append(quote["text"])
    for sentence in re.split(r"[。！？!？\n]", reply):
        if not _MISATTRIBUTION.search(sentence):
            continue
        titles = {title for text in assistants for title in _TITLE.findall(text) if title in sentence}
        if any(any(title in text for text in assistants) and not any(title in text for text in users)
               for title in titles):
            return _SAFE_REPLY
    return reply
