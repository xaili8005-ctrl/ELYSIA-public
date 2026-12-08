"""跨模块共用工具：时间、ID、哈希、JSON 规范化、文本分词。"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timezone
from typing import Any


def now() -> datetime:
    return datetime.now(timezone.utc)


def now_iso(*, timespec: str = "seconds") -> str:
    return now().isoformat(timespec=timespec)


def parse_iso(value: str | None) -> datetime:
    if not value:
        return now()
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return now()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def new_id(prefix: str = "") -> str:
    token = secrets.token_hex(8)
    return f"{prefix}_{token}" if prefix else token


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_payload(payload: Any) -> str:
    return sha256_hex(canonical_json(payload))


def json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def json_loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def tokenize(text: str) -> set[str]:
    """轻量分词：英文按词，中文按单字，用于朴素检索与冲突检测。"""
    return {t.lower() for t in _TOKEN_RE.findall(text or "")}


_STOPWORDS = {
    "的", "了", "是", "我", "你", "他", "她", "它", "在", "有", "和", "就",
    "不", "也", "都", "这", "那", "吗", "呢", "啊", "吧", "么", "什么", "怎么",
    "the", "a", "an", "is", "are", "i", "you", "to", "of", "and", "in", "it",
}

# 查询侧泛化词：这些词几乎能与任何对话记忆词面重合（如「我很想了解」），
# 在检索查询侧必须剔除，否则任何新提问都会「匹配」到旧对话、虚增可信度。
# 只用于查询侧过滤（memory.search），记忆侧不过滤。
GENERIC_QUERY_TOKENS = _STOPWORDS | {
    # 单字泛化
    "很", "也", "被", "让", "把", "给", "跟", "对", "会", "能", "要", "想",
    "说", "看", "做", "用", "好", "大", "小", "多", "少", "个", "中", "上",
    "们", "刚", "才", "还", "可", "再", "又", "太", "真", "挺",
    # 双字与短语 bigram
    "知道", "了解", "告诉", "记得", "喜欢", "希望", "需要", "觉得", "关于",
    "哪些", "为什么", "如何", "可以", "一下", "这个", "那个", "现在", "今天",
    "真的", "非常", "特别", "什么", "怎么", "我们", "你们", "他们", "她们",
    "它们", "自己", "还是", "就是", "还有", "以及", "或者", "但是",
    "可是", "刚才", "还在", "是我", "咱们", "刚刚", "之前", "前面",
    "聊了", "在聊", "说话", "这样", "那样", "不会", "没有", "不是",
}


def keywords(text: str) -> set[str]:
    """轻量检索分词：英文按词；中文保留单字并叠加相邻双字 bigram。

    单字匹配召回广但噪声大（「记」「得」到处都是），bigram（「记得」「名字」）
    匹配精度高，两者叠加在朴素检索里取得较好的召回/精度平衡。
    """
    filtered = {t for t in tokenize(text) if t not in _STOPWORDS}
    # 中文相邻双字组合
    for segment in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        for i in range(len(segment) - 1):
            bigram = segment[i: i + 2]
            if bigram not in _STOPWORDS:
                filtered.add(bigram)
    return filtered


def contains_any(text: str, words: list[str] | set[str]) -> bool:
    lowered = (text or "").lower()
    return any(word.lower() in lowered for word in words)


_NON_ASSERTIVE_MEMORY_PREFIXES = (
    "按用户", "本轮", "本次", "今天按", "今天共读", "今天完成", "依照", "陪爱莉希雅",
    "请", "你是语文老师", "我是语文老师", "下面是", "以下材料", "原文：",
    "补充本回", "接着核对", "现在请", "我们继续", "请把", "请根据", "阅读以下",
)


def is_conflict_assertion_candidate(text: str) -> bool:
    """Whether text is a compact assertion suitable for negation checks.

    Conversation prompts, quoted source passages, and dated progress notes are
    not stable factual assertions. Their instructional negations otherwise
    create false pending conflicts with unrelated reading records.
    """
    value = (text or "").strip()
    if not value or len(value) > 2000:
        return False
    if "<chapter>" in value or "原文：" in value or "以下材料" in value:
        return False
    head = value[:100].lstrip("【［《（(\"'“‘ ").lower()
    return not any(head.startswith(prefix.lower()) for prefix in _NON_ASSERTIVE_MEMORY_PREFIXES)


# 否定词表：用于判断关键词是否处于否定语境。
# 注意：中文单字否定词（不/未/无）极其常见（如「不必」「未来」），
# 直接用整句 contains_any 判断会产生大量误报，必须配合
# contradict_by_negation 的「否定紧邻多字关键词」窗口判断使用。
NEGATIONS = {"不", "没有", "并非", "不是", "未", "无", "别", "never", "not", "no"}

# 疑问框架标记：关键词若处于这类标记附近，说明它出现在疑问/选择句中，
# 只是「被提到」，不是「被断言」，不能与否定构成矛盾
# （例：「是事实陈述还是期待？」里的「期待」 vs 「不是期待」）。
QUESTION_MARKERS = {"还是", "是否", "什么", "怎么", "吗", "？", "?"}

# 双重否定短语：否定词自身再被否定时语义回到肯定
# （「我不是不喜欢」= 我喜欢，「并非不」= 肯定），
# 因此不能把它当作对被修饰词的否定，否则会与同向的肯定陈述误判为矛盾。
DOUBLE_NEGATION_PATTERNS = (
    "不是不", "并不是不", "并非不", "不是没", "并非没",
    "没有不", "不能不", "不可不", "无不", "不是没有",
)

# 程度修饰字：允许否定词与关键词之间夹带这些字（不太喜欢 / 不很喜欢），
# 但不允许夹带其他实义字——否则说明否定修饰的是别的词。
# 例如「我不喜欢崩坏3」中「不」修饰「喜欢」，跨词 bigram「欢崩」不能借用这个否定。
DEGREE_MODIFIER_CHARS = set("太很特非常怎么那么多够再还都大")


def _negation_attached(prefix: str) -> bool:
    """否定是否绑定到紧邻的关键词（允许中间夹程度副词）。"""
    if not prefix:
        return False
    # 情况 1：否定词直接紧邻关键词（不喜欢 / 没有崩坏 / 并非如此）
    if any(prefix.endswith(neg) for neg in NEGATIONS):
        return True
    # 情况 2：否定词后紧跟程度副词（不太喜欢 / 不很喜欢）
    for neg in NEGATIONS:
        idx = prefix.rfind(neg)
        if idx == -1:
            continue
        tail = prefix[idx + len(neg):]
        if tail and all(ch in DEGREE_MODIFIER_CHARS for ch in tail):
            return True
    return False


def _occurrences(text: str, token: str) -> list[tuple[int, int]]:
    """返回 token 在 text 中的全部出现区间 [(start, end), ...]。"""
    spans: list[tuple[int, int]] = []
    start = 0
    lowered = (text or "").lower()
    while True:
        idx = lowered.find(token, start)
        if idx == -1:
            break
        spans.append((idx, idx + len(token)))
        start = idx + len(token)
    return spans


def _negated_spans(text: str, kw: str, window: int = 2) -> list[tuple[int, int]]:
    """返回关键词 kw 在 text 中处于否定语境的出现区间。

    判定标准：否定词出现在关键词前 window 个字符的窗口内，
    且否定必须绑定到紧邻关键词（中间只允许夹程度副词），
    关键词必须是 ≥2 字符的有语义单元（词或双字 bigram）。
    窗口取 2：中文否定词（不/没有/并非/不是）直接紧邻被否定词，
    例如「不喜欢崩坏3」中「不」否定的是「喜欢」而非隔着两个字的「崩坏」。
    单字（如「待」）语义不明——「不是期待」与「怎样看待」中的「待」
    毫无关联，若参与否定绑定会产生大量误报，故跳过。
    「绑定」判定同时拦住跨词 bigram 噪声：如「不喜欢崩坏」里的「欢崩」
    中间隔着实义字「喜」，说明否定修饰的是「喜欢」，不能算「欢崩」被否定。
    """
    if len(kw) < 2:
        return []
    lowered = (text or "").lower()
    spans: list[tuple[int, int]] = []
    for start, end in _occurrences(lowered, kw.lower()):
        prefix = lowered[max(0, start - window): start]
        if not _negation_attached(prefix):
            continue
        # 双重否定：否定词本身又被否定（「不是不」「并非不」）时语义回到肯定，
        # 该出现不算否定语境。
        wide = lowered[max(0, start - 5): start]
        if any(pat in wide for pat in DOUBLE_NEGATION_PATTERNS):
            continue
        spans.append((start, end))
    return spans


def _in_question_frame(text: str, start: int, end: int, window: int = 2) -> bool:
    """判断出现区间 [start, end) 是否处于疑问框架（前/后 window 字符内含疑问标记）。"""
    lowered = (text or "").lower()
    prefix = lowered[max(0, start - window): start]
    suffix = lowered[end: end + window]
    return any(m in prefix or m in suffix for m in QUESTION_MARKERS)


# 态度谓词：否定这类词时必须比对两侧谈论对象是否同一主体
ATTITUDE_PREDICATES = {"喜欢", "讨厌", "想去", "想要", "觉得", "认为"}

_OBJECT_DELIMITERS = "。！？，、；;,.!?\n"


def _object_region(text: str, start: int, end: int) -> str:
    """取区间 [start, end) 之后到最近边界符（或句末）的宾语区域。"""
    tail = text[end:]
    for index, char in enumerate(tail):
        if char in _OBJECT_DELIMITERS:
            return tail[:index]
    return tail


def _distinctive_keywords(region: str) -> set[str]:
    """宾语区域中的主体性关键词：多字且非态度谓词。"""
    return {
        kw for kw in keywords(region)
        if len(kw) >= 2 and kw not in ATTITUDE_PREDICATES
    }


def _subjects_match(
    negated_text: str, neg_span: tuple[int, int],
    asserted_text: str, assert_span: tuple[int, int],
) -> bool:
    """第四层防误报：态度谓词被否定时，比对两侧宾语区域谈论的对象。

    否定侧宾语区域含有多字主体词而断言侧全句不含（反向同理），
    视为两句话谈论不同对象（如「原神的美术风格」vs「星穹铁道的
    美术风格」），不构成矛盾。
    代价：一侧多带并列宾语（「…设定和音乐」vs「…设定」）会被保守
    跳过——宁可漏登记待核查，不把不同对象误报为矛盾。
    """
    neg_region = _object_region(negated_text, *neg_span)
    assert_region = _object_region(asserted_text, *assert_span)
    asserted_kws = keywords(asserted_text)
    for kw in _distinctive_keywords(neg_region):
        if kw not in asserted_kws:
            return False
    negated_kws = keywords(negated_text)
    for kw in _distinctive_keywords(assert_region):
        if kw not in negated_kws:
            return False
    return True


def contradict_by_negation(left: str, right: str, min_shared: int = 2) -> bool:
    """朴素矛盾判断：两条文本共享足够多字关键词，且同一关键词在一方被否定、
    另一方作为肯定断言出现（疑问引用不算断言）。

    相比「整句是否含否定词」的旧启发式，本实现有四层防误报：
    1. 否定必须紧邻多字关键词（单字无语义，跳过）；
    2. 断言侧的出现若处于疑问框架（还是/吗/？等），视为引用而非断言；
    3. 断言侧的出现若被疑问框架内的共享关键词区间覆盖（如「是期」被
       「还是期待」中的「期待」覆盖），视为跨界 bigram 噪声，跳过。
    4. 态度谓词（喜欢/讨厌/想去等）被否定时，两侧宾语区域的主体词
       须互相包含——「原神的美术风格」与「星穹铁道的美术风格」这类
       谈论不同对象的两句话不构成矛盾。
    避免把「她来自崩坏3」与「你不必扮演崩坏3的角色」这类相容内容误判为矛盾。
    """
    overlap = keywords(left) & keywords(right)
    if len(overlap) < min_shared:
        return False
    multi = {kw for kw in overlap if len(kw) >= 2}

    for negated_text, asserted_text in ((left, right), (right, left)):
        for kw in multi:
            neg_spans = _negated_spans(negated_text, kw)
            if not neg_spans:
                continue
            if _negated_spans(asserted_text, kw):
                # 双方都否定同一关键词 → 不构成矛盾
                continue
            for start, end in _occurrences(asserted_text.lower(), kw.lower()):
                if _in_question_frame(asserted_text.lower(), start, end):
                    continue
                # 覆盖检查：该断言出现是否被疑问框架内的其他共享关键词覆盖
                subsumed = False
                for kw2 in multi:
                    if kw2 == kw:
                        continue
                    for s2, e2 in _occurrences(asserted_text.lower(), kw2.lower()):
                        if max(start, s2) < min(end, e2) and _in_question_frame(
                            asserted_text.lower(), s2, e2
                        ):
                            subsumed = True
                            break
                    if subsumed:
                        break
                if not subsumed:
                    # 宾语主体比对覆盖所有多字关键词：
                    # "我没有去过北京" vs "我去过上海" —— 共享"去过"但宾语不同，
                    # 不算矛盾。态度谓词和普通动词一视同仁。
                    if not all(
                        _subjects_match(negated_text, ns, asserted_text, (start, end))
                        for ns in neg_spans
                    ):
                        continue
                    return True
    return False


def truncate(text: str, limit: int = 120) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"
