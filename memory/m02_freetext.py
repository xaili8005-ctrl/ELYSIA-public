"""Stage 1B deterministic Chinese free-text prototype; inputs carry no expected labels."""
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import re

from core.utils import DOUBLE_NEGATION_PATTERNS, is_conflict_assertion_candidate
from memory.dialogue_context import classify_dialogue

@dataclass(frozen=True, slots=True)
class FreeTextRecordInput:
    record_id: str
    raw_text: str
    source_type: str
    source_ref: str | None
    utterance_time: str | None
    recorded_time: str
    speaker_role: str = "user"

@dataclass(frozen=True, slots=True)
class Claim:
    record_id: str
    source_ref: str | None
    source_text: str
    source_start: int
    source_end: int
    modality: str
    subject: str
    entity: str
    attribute: str
    predicate: str
    value: str
    value_exclusive: bool
    is_explicit_switch: bool
    polarity: str
    negation_pattern: str
    time_scope: str
    condition: str | None

CLAUSE_BOUNDARY = re.compile(r"[，,；;]\s*(?=(?:但|不过)?(?:我)?(?:现在|目前|以前|过去|最近|以后))")
REPORT = re.compile(r"^(?:其实[，,]?|据说|听说|有人说)")
CORRECTION = re.compile(r"^(?:(?:刚才|刚刚|之前|上一句)?(?:我)?(?:说错了|讲错了|记错了|纠正一下|更正一下))[，,:：。\s]+")
LEAD = re.compile(r"^(?:(?:其实是|其实|说实话|老实说|实际上|不过|但)[，,：:\s]*|[我他她你]|(?:以前|过去|目前|现在|最近|平时|还是|更|很|就|只))")
EXPLICIT_YEAR = re.compile(r"(?<!\d)(20\d{2})\s*年")
CONDITION = re.compile(r"^在([^，。！？?!,]{1,32}?(?:房间里|地铁里|学校|家里|办公室|课堂上))[，,\s]*")
CAPABILITY = re.compile(r"能(?:吃|喝|专注|熬夜)|吃(?:得|不)了|吃不下|喝(?:得|不)了|喝不下|受不了|扛不住|(?:无|没办)法专注|熬(?:得|不)了夜|能不能|不能")
PREFERENCE = re.compile(r"喜欢|爱吃|爱喝|偏爱|讨厌|改喝|改吃|换成")
NEUTRAL = re.compile(r"无所谓|谈不上喜欢也不讨厌|没感觉|觉得一般")
DEGREE = re.compile(r"一(?:丁)?点|丝毫|完全|根本|绝对|都|也不")
NEGATIVE = re.compile(r"不喜欢|讨厌|不爱|不吃|不喝|不专注|不了|不能|无法|吃不下|喝不下|扛不住|没去过")
SWITCH = re.compile(r"(?:最近|现在|目前)?(?:改喝|改吃|换成|改用)")
CLOCK = re.compile(r"(?:周|星期)([一二三四五六日天])\s*(上午|下午|晚上|中午)?\s*([0-9一二两三四五六七八九十]{1,3})点(?:(\d{1,2})分)?")
EVENT = re.compile(r"^(.+?(?:会议|评审会))\s*(?:定在|安排在|其实是|是|在)")
PROJECT = re.compile(r"^项目\s*([A-Za-z0-9\u4e00-\u9fff]+?)\s*(?:使用|采用|用)\s*([A-Za-z][A-Za-z0-9._+-]*)")
RESIDENCE = re.compile(r"(?:常驻|住在|搬到)([\u4e00-\u9fff]{1,12})")
LOCATE_VISIT = re.compile(r"(?:没有|没)?去过([\u4e00-\u9fff]{1,12})")

def clock_time(text):
    match = CLOCK.search(text)
    if not match:
        return None
    day, half, hour_text, minutes = match.groups()
    if hour_text.isdecimal():
        hour = int(hour_text)
    else:
        digits = dict(zip("一二两三四五六七八九", (1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
        tens, sep, units = hour_text.partition("十")
        hour = (10 * digits.get(tens, 1) + digits.get(units, 0)) if sep else digits.get(tens, 0)
    if half in {"下午", "晚上", "中午"} and hour < 12:
        hour += 12
    return f"周{'日' if day == '天' else day}{hour:02d}:{int(minutes or 0):02d}"

def polarity_of(text):
    if NEUTRAL.search(text):
        return "neutral", "none"
    if any(pattern in text for pattern in DOUBLE_NEGATION_PATTERNS):
        return "positive", "double_negation"
    if NEGATIVE.search(text):
        return "negative", "degree_negation" if DEGREE.search(text) else "direct"
    return "positive", "none"

def content_slot(text):
    event = EVENT.match(text)
    if event and (when := clock_time(text)):
        return (event[1], "fact_state", "meeting_time", when, True)
    if match := PROJECT.match(text):
        return ("数据库", "fact_state", "uses_db", match[2], False)
    if match := RESIDENCE.search(text):
        return ("常驻地", "fact_state", "resides_in", match[1], True)
    if match := LOCATE_VISIT.search(text):
        return ("到访地", "experience", "visited_place", match[1], False)
    preference = PREFERENCE.search(text) or NEUTRAL.search(text)
    if preference:
        if "辣" in text:
            return ("辣", "preference", "taste_preference", "辣", False)
        if "酒" in text:
            return ("酒", "preference", "drink_preference", "酒", False)
        if "剧情" in text:
            value = re.sub(r"^(?:吃|喝)", "", text[preference.end():]).strip("的 ")
            return ("剧情", "preference", "story_preference", value, False)
        if drink := re.search(r"(?:喝|喜欢|偏爱|讨厌|换成)(?:喝)?([^，。！？?,]{1,16})$", text):
            return ("饮品", "preference", "drink_preference", drink[1], False)
    if CAPABILITY.search(text):
        for noun, slot, predicate in [
            ("辣", "辣", "spicy_tolerance"), ("酒", "酒", "alcohol_tolerance"),
            ("专注", "专注", "focus_ability"), ("夜", "熬夜", "sleep_loss_tolerance"),
        ]:
            if noun in text:
                return (slot, "capability", predicate, slot, True)
    return ("", "", "", "", False)

def time_scope(record, raw, attribute, predicate):
    if predicate != "meeting_time" and (year := EXPLICIT_YEAR.search(raw)):
        return f"explicit:{year[1]}"
    temporal = re.search(r"现在|目前|过去|以前|最近|以后|将来|刚才|刚刚", raw)
    if record.utterance_time is None and (temporal or attribute in {"capability", "fact_state"}):
        return "uncertain_legacy"
    # The first explicit temporal qualifier gives the current clause its scope.
    if temporal and temporal[0] in {"过去", "以前"}:
        return "past"
    if temporal and temporal[0] in {"以后", "将来"}:
        return "future"
    if temporal or attribute in {"capability", "fact_state"}:
        return "current"
    return "timeless"

def clause_claim(record, raw, begin, end):
    original = record.raw_text
    assert type(begin) is int and type(end) is int and 0 <= begin < end <= len(original)
    assert original[begin:end] == raw
    context = classify_dialogue(raw)
    modality = "assertion"
    subject = "self" if record.speaker_role == "user" else f"speaker:{record.speaker_role}"
    content = raw.strip("。！？!? ")
    correction = CORRECTION.match(content)
    if raw.endswith(("？", "?")):
        modality = "question"
    elif context.kind in {"hypothesis", "non_assertion", "uncertain"}:
        modality = context.kind if context.kind != "uncertain" else "non_assertion"
    elif context.kind == "reported" or re.match(r"^(?:据说|听说|有人说)", content):
        modality = "reported"
        subject = "third_party:" + (context.reported_by or "unknown")
        if context.reported_by:
            content = re.sub(r"^" + re.escape(context.reported_by) + r"(?:说|提到|告诉我)[，,:：\s]*", "", content)
        else:
            content = REPORT.sub("", content, count=1)
    elif correction or context.kind == "correction":
        modality = "correction"
        content = content[correction.end():] if correction else context.claim
    elif not is_conflict_assertion_candidate(raw):
        modality = "non_assertion"
    condition_match = CONDITION.match(content)
    condition = condition_match[1] if condition_match else None
    if condition_match:
        content = content[condition_match.end():]
    if modality == "assertion" and context.kind == "conditional" and not condition:
        modality = "hypothesis"
    content = EXPLICIT_YEAR.sub("", content, count=1).strip()
    while lead := LEAD.match(content):
        content = content[lead.end():].strip()
    entity, attribute, predicate, value, exclusive = content_slot(content)
    if match := PROJECT.match(content):
        subject = "project:" + match[1]
    if not predicate and modality == "assertion":
        return None
    if modality == "non_assertion":
        entity, attribute, predicate, value, exclusive = "", "", "", "", False
    polarity, negation = polarity_of(content) if predicate else ("neutral", "none")
    scope = time_scope(record, content if predicate == "meeting_time" else raw, attribute, predicate)
    return Claim(
        record.record_id, record.source_ref, raw, begin, end, modality, subject,
        entity, attribute, predicate, value, exclusive, bool(attribute == "preference" and SWITCH.search(content)),
        polarity, "reversal" if modality == "correction" else negation, scope, condition,
    )

def extract(record):
    text = record.raw_text
    if record.source_type == "DREAM" or not text.strip():
        return ()
    initial = classify_dialogue(text)
    # Keep the scope of a hypothesis or quote across its punctuation.
    boundaries = list(CLAUSE_BOUNDARY.finditer(text)) if initial.kind not in {"hypothesis", "reported", "non_assertion"} else []
    spans = []
    start = 0
    for boundary in boundaries:
        spans.append((start, boundary.start()))
        start = boundary.end()
    spans.append((start, len(text)))
    result = []
    for start, end in spans:
        source = text[start:end]
        start += len(source) - len(source.lstrip())
        end -= len(source) - len(source.rstrip())
        if end > start:
            claim = clause_claim(record, text[start:end], start, end)
            if claim:
                if record.source_type == "REPORTED":
                    claim = replace(claim, modality="reported")
                result.append(claim)
    return tuple(result)

def slot_alignment(old, new):
    if not all(c.modality in {"assertion", "correction"} and c.predicate for c in (old, new)):
        return False, "non_assertion_modality"
    for name in ("subject", "attribute", "predicate", "entity", "condition"):
        if getattr(old, name) != getattr(new, name):
            return False, f"{name}_mismatch"
    return True, None

def time_relation(old, new, older_record, new_record):
    scopes = {old.time_scope, new.time_scope}
    if "uncertain_legacy" in scopes:
        return "unknown"
    if old.time_scope.startswith("explicit:") and new.time_scope.startswith("explicit:"):
        return "overlap" if old.time_scope == new.time_scope else "disjoint"
    days = [datetime.fromisoformat(record.utterance_time).date() if record.utterance_time else None
            for record in (older_record, new_record)]
    if old.attribute == "preference" and "最近" in new.source_text and all(days) and days[0] < days[1]:
        return "progression"
    if scopes in ({"past", "current"}, {"future", "current"}, {"past", "future"}):
        return "disjoint" if all(days) and days[0] == days[1] else "unknown"
    if old.time_scope == new.time_scope == "current":
        return "overlap" if all(days) and days[0] == days[1] else "unknown"
    if "timeless" in scopes or len(scopes) == 1:
        return "overlap"
    return "unknown"

def evaluate(old_record, new_record, resolve):
    old_claims = extract(old_record)
    new_claims = old_claims if old_record.record_id == new_record.record_id else extract(new_record)
    comparisons = []
    for old_index, old in enumerate(old_claims):
        for new_index, new in enumerate(new_claims):
            if old_record.record_id == new_record.record_id and old_index >= new_index:
                continue
            aligned, reason = slot_alignment(old, new)
            relation = time_relation(old, new, old_record, new_record) if aligned else None
            old_ref, new_ref = (resolve(record, claim) if aligned else None
                                for record, claim in ((old_record, old), (new_record, new)))
            result = "non_conflict"
            if aligned and relation != "disjoint":
                if not old_ref or not new_ref or relation == "unknown":
                    result = "insufficient_evidence"
                elif new.modality == "correction":
                    same_session = old_ref["session"] == new_ref["session"] and bool(old_ref["session"])
                    older = old_record.utterance_time and new_record.utterance_time and (
                        datetime.fromisoformat(old_record.utterance_time) < datetime.fromisoformat(new_record.utterance_time)
                    )
                    if same_session and older:
                        result = "fact_correction"
                    else:
                        result = "insufficient_evidence"
                elif relation == "progression" and new.attribute == "preference" and new.is_explicit_switch and old.value != new.value:
                    result = "preference_change"
                elif relation == "overlap":
                    opposite = old.value == new.value and {old.polarity, new.polarity} == {"positive", "negative"}
                    exclusive = (old.value_exclusive and new.value_exclusive and
                                 old.polarity == new.polarity == "positive" and old.value != new.value)
                    if opposite or exclusive:
                        result = "unresolved_conflict"
            comparisons.append({
                "old_index": old_index, "new_index": new_index, "slot_aligned": aligned,
                "reason": reason, "time_relation": relation, "category": result,
                "recommended_action": "suggest_pending_conflict" if result == "unresolved_conflict" else None,
                "sources": [old_ref, new_ref],
            })
    return {"old": [asdict(claim) for claim in old_claims], "new": [asdict(claim) for claim in new_claims],
            "comparisons": comparisons}
