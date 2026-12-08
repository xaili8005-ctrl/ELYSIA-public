"""Recognize explicit contexts in user messages before they become evidence."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DialogueContext:
    kind: str
    claim: str = ""
    reported_by: str = ""
    clauses: tuple[tuple[str, str], ...] = ()


_CORRECTION = re.compile(
    r"^(?:刚才|刚刚|之前|上一句)?(?:我)?(?:说错了|讲错了|更正一下|纠正一下)"
    r"[，,:：。\s]+(.+)$"
)
_CORRECTION_SUFFIX = re.compile(
    r"^(.+?)[，,。]\s*(?:之前|刚才|刚刚)(?:是)?(?:我)?(?:说错了|讲错了)[。！!\s]*$"
)
_REPORT = re.compile(
    r"^((?:我(?:的)?)?(?:朋友|同事|家人|妈妈|爸爸|老师)|他(?:们)?|她(?:们)?|小[\u4e00-\u9fff]{1,2}?)"
    r"(?:告诉我|说|提到)[：:,，\s]*(.+)$"
)
_ATTRIBUTED_QUOTE = re.compile(r"^([\u4e00-\u9fff]{2,8}?)(?:说|提到)[：:]\s*(.+)$")
_HEARD_REPORT = re.compile(
    r"^我(?:刚才|刚刚|昨天)?听([\u4e00-\u9fff]{1,12}?)(?:说|提到)[：:,，\s]*(.+)$"
)
# These fixed words end in 时 without introducing a condition.
_TIME_CONDITION = r"(?:的时候|(?<![平有随暂准按同及小])时)"
_CONDITIONAL_CLAUSE = re.compile(
    rf"^(?:在)?([^，。！？；、,!?;]{{1,16}}?)(?:{_TIME_CONDITION}|我(?=不?吃|不?喝|不?用))"
    r"(我?[^，。！？；,!?;]+)$"
)
_IMPLICIT_CLAUSE = re.compile(
    r"^([^，。！？；、,!?;]{1,12}?)(不(?:太)?(?:吃|喝|用)[^，。！？；,!?;]+)$"
)


def classify_dialogue(text: str) -> DialogueContext:
    value = text.strip()
    if re.match(r"^(?:我(?:还)?(?:不确定|不知道|不太确定|猜|怀疑)|我?(?:好像|似乎|也许|可能|大概|说不准))", value):
        return DialogueContext("uncertain")
    if re.match(r"^(?:如果|假如|假设|倘若|要是|若是|即使|(?:我)?(?:在)?想象(?:着|一下)?|设想一下)", value):
        return DialogueContext("hypothesis")
    if re.match(r"^我(?:没有|没|并未|从未)(?:说|提|表示|声称|承认)", value):
        return DialogueContext("non_assertion")
    report = _REPORT.match(value) or _ATTRIBUTED_QUOTE.match(value) or _HEARD_REPORT.match(value)
    if report:
        return DialogueContext("reported", reported_by=report[1])
    correction = _CORRECTION.match(value) or _CORRECTION_SUFFIX.match(value)
    if correction:
        claim = re.sub(r"^其实[，,\s]*", "", correction[1].strip())
        claim = re.sub(r"^我其实[，,\s]*", "我", claim)
        return DialogueContext("correction", claim=claim)

    parts = re.split(r"[，,；;]\s*(?:但是|不过|但)?", value.rstrip("。"))
    first = _CONDITIONAL_CLAUSE.fullmatch(parts[0])
    if first and not first[1].startswith(("我", "他", "她", "你")):
        clauses = [(first[1], first[2])]
        for part in parts[1:]:
            clause = _CONDITIONAL_CLAUSE.fullmatch(part) or _IMPLICIT_CLAUSE.fullmatch(part)
            if not clause:
                return DialogueContext("conditional")
            clauses.append((clause[1], clause[2]))
        return DialogueContext("conditional", clauses=tuple(clauses))
    if re.match(rf"^(?:只要|只有|除非|在[^，。]{{1,20}}(?:{_TIME_CONDITION}|情况下))", value):
        return DialogueContext("conditional")
    return DialogueContext("statement")


def is_explicit_reversal(previous: str, replacement: str) -> bool:
    """Require the same first-person claim with only its polarity changed."""
    def claim(text: str) -> tuple[str, bool]:
        value = text.strip().rstrip("。！! ")
        value = re.sub(r"^我(?:现在|目前|此刻)", "我", value)
        value = re.sub(r"^我是([吃喝].+)的$", r"我\1", value)
        match = re.fullmatch(r"我(不)?(喜欢|爱|吃|喝|住在|是|有)(.+)", value)
        if not match or re.search(r"[，。！；、,!?;？\n]|不是|并非|不喜欢", match[3]):
            return "", False
        topic = re.sub(r"^吃(.+)$", r"\1", match[3]) if match[2] in {"喜欢", "爱"} else match[3]
        predicate = "喜欢" if match[2] in {"喜欢", "爱", "吃"} else match[2]
        return predicate + ":" + topic, bool(match[1])

    left, negative_left = claim(previous)
    right, negative_right = claim(replacement)
    return bool(left and left == right and negative_left != negative_right)
