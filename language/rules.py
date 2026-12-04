"""默认语言分析保留已有规则的能力范围，不声称完成指代或时间推理。"""
from __future__ import annotations

import re

from core.utils import contains_any, truncate
from language.contracts import LanguageAnalysis, LanguageClaim, TurnContext
from memory.dialogue_context import classify_dialogue
from language.chat_recall import is_recall_question, QUESTION_END

QUESTION_WORDS = ["吗", "什么", "怎么", "为什么", "是否", "?", "？", "如何", "多少"]
SELF_SUBJECT = re.compile(
    r"^我(?:的(?:名字|偏好|习惯|工作|家人|居住地|所在地)|"
    r"不|没|并非|并未|从没|从未|以前|现在|最近|小时候|"
    r"叫|名叫|住|来自|最?喜欢|爱|偏好|习惯|是|有|希望|想让|吃|喝|养)"
)
MEMORY_QUESTION = re.compile(r"你(?:还)?记得|我(?:之前|刚才|上次|以前)(?:说|提到|告诉你)")
_MEMORY_COMMAND = re.compile(
    r"^\s*(?:请你?记住|帮我记住|记住(?=[，,:：\s]|$))(?!了吗|了么|了没|吗)[，,:：\s]*"
)
_PERSON_LOCATION_QUESTION = re.compile(r"^\s*([她他])(?:刚才|现在|后来)?(?:在(?:哪|什么地方)|.*(?:放在|在)(?:哪|什么地方))")
_PERSON_REFERENCE = re.compile(r"[她他]")
_CLARIFICATION_ANSWER = re.compile(
    r"^\s*(?:(?:我|你)(?:问|说|指的是)(?:的是|的)?|(?:你)?指的是|是)?"
    r"(?P<subject>[\u4e00-\u9fff]{2,4})[。！!？?]?\s*$"
)
_CLARIFICATION_QUESTION = re.compile(r"(?:[她他]|哪一|哪个|是谁|指的是|指谁)[^。！？!?]{0,80}[？?]")
_NAMED_ACTION = re.compile(r"(?:^|[，,。；;])\s*(小[\u4e00-\u9fff]{1,2}?)(?=在|把|拿|放|整理|去了|走|说)")
_NAMED_PAIR = re.compile(r"(?:^|[，,。；;])\s*(小[\u4e00-\u9fff]{1,2}?)[和与、](小[\u4e00-\u9fff]{1,2}?)(?=都|一起|在)")
_STANDALONE_USER_FACT = re.compile(
    r"(?:(?:现在|目前)我(?:更)?喜欢喝(?P<tea>[\u4e00-\u9fff]{1,9}茶)|"
    r"我(?:已经|刚刚?|新)?(?:领养|收养)了(?:一只)?(?:兔子|小兔|小猫|小狗|猫|狗)"
    r"[，,]\s*(?:它|这只(?:兔子|小兔|小猫|小狗|猫|狗))(?:叫|名叫)(?P<pet>[\u4e00-\u9fff]{1,8}))[。！!]?"
)
_OPEN_FACT_WORDS = re.compile(r"可能|也许|大概|据说|好像|或许|如果|不是|不一定|之类|还是|前面|刚才|什么|[的这那它我或]")
_SELF_TIME = re.compile(r"^(?:我)?(以前|过去|曾经|小时候|现在|目前|最近|昨天|今天|去年|今年)")
_SELF_NEGATION = re.compile(r"^我(?:(?:以前|现在|目前|最近|从来)\s*)?(?:不|没|并非|并未|从未)")


def memory_payload_start(text: str) -> int | None:
    command = _MEMORY_COMMAND.match(text)
    return command.end() if command else None


def standalone_user_fact(text: str) -> bool:
    match = _STANDALONE_USER_FACT.fullmatch(text.strip())
    return bool(match and not _OPEN_FACT_WORDS.search(match["tea"] or match["pet"]))


def clarified_person_question(context: TurnContext) -> str | None:
    if not context.history_available or len(context.history) < 3:
        return None
    previous_question, clarification = context.history[-2:]
    if previous_question.role != "user" or clarification.role != "assistant":
        return None
    answer = _CLARIFICATION_ANSWER.fullmatch(context.request.text)
    references = list(_PERSON_REFERENCE.finditer(previous_question.content))
    if (answer is None or len(references) != 1 or not _CLARIFICATION_QUESTION.search(clarification.content)
            or not contains_any(previous_question.content, QUESTION_WORDS)):
        return None
    subject = answer["subject"]
    if not any(item.role == "user" and subject in item.content for item in context.history[:-2]):
        return None
    reference = references[0]
    return previous_question.content[:reference.start()] + subject + previous_question.content[reference.end():]


class RulesLanguageAnalyzer:
    def analyze(self, context: TurnContext) -> LanguageAnalysis:
        text = context.request.text
        if is_recall_question(text):
            return LanguageAnalysis(
                context.request, (LanguageClaim(text, text, 0, len(text), kind="question"),),
                is_question=True, understanding=text, retrieval_query=text, refers_to_memory=True,
            )
        resolved_question = clarified_person_question(context)
        if resolved_question is not None:
            return LanguageAnalysis(
                request=context.request,
                claims=(LanguageClaim(text, text, 0, len(text), kind="question"),),
                is_question=True, understanding=f"继续回答已确认对象的问题：{resolved_question}",
                retrieval_query=resolved_question, provider="local-reference",
                refers_to_memory=True, resolved_question=resolved_question,
            )
        parsed = classify_dialogue(text)
        person_query = _PERSON_LOCATION_QUESTION.match(text)
        is_question = bool(person_query) or contains_any(text, QUESTION_WORDS)
        colloquial = QUESTION_END.search(text)
        ambiguous = bool(colloquial and colloquial[0].strip("。？！!? ") in {"吧", "呢"} and not is_question)
        is_question = is_question or bool(colloquial)
        clarifications = ()
        if person_query:
            latest_user = next((item.content for item in reversed(context.history) if item.role == "user"), "")
            people = _NAMED_ACTION.findall(latest_user)
            for pair in _NAMED_PAIR.findall(latest_user):
                people.extend(pair)
            people = list(dict.fromkeys(people))
            if len(people) == 2:
                clarifications = (f"你说的“{person_query[1]}”是指{people[0]}还是{people[1]}？",)
            elif len(people) > 2:
                clarifications = (f"你说的“{person_query[1]}”是指哪一位？",)
        clauses = parsed.clauses or (("", parsed.claim or text),)
        claims = tuple(
            LanguageClaim(
                text=claim, source_text=text, source_start=0, source_end=len(text),
                kind=("uncertain" if ambiguous else "question") if colloquial and parsed.kind == "statement" else
                     "question" if clarifications and parsed.kind == "statement" else parsed.kind,
                reported_by=parsed.reported_by, condition=condition,
                time_reference=stamp[1] if (stamp := _SELF_TIME.match(claim.strip())) else "",
                polarity="negative" if _SELF_NEGATION.match(claim.strip()) else "unknown",
                subject="user" if parsed.kind in {"statement", "correction"}
                and SELF_SUBJECT.match(claim.strip()) else "unknown",
            )
            for condition, claim in clauses
        )
        return LanguageAnalysis(
            request=context.request, claims=claims,
            is_question=is_question,
            understanding=truncate(text, 120), retrieval_query=text,
            clarifications=clarifications,
            refers_to_memory=is_question and bool(MEMORY_QUESTION.search(text)),
        )
