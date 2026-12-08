"""Conservative evidence matching for common memory questions."""
import re

from memory.dialogue_context import classify_dialogue
from memory.memory_types import Memory, SourceType


TICKET_STATUS_QUESTION = re.compile(
    r"(?:取消|退).{0,8}(?:火车|高铁|动车)?票|退票(?:了|完成|吗)|"
    r"(?:这张票|车票|火车票|高铁票|动车票).{0,6}(?:退了|退掉|取消了)"
)
TICKET_TIMES = re.compile(
    r"(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]|\d{4}年|"
    r"前年|去年|今年|明年|上个月|上月|本月|这个月|下个月|"
    r"(?:上|本|这|下)(?:周|星期)[一二三四五六日天]?|"
    r"前天|昨天|今天|明天|(?:周|星期)[一二三四五六日天]"
)
TRAIN_NUMBER = re.compile(r"(?<![A-Z0-9])[GCDZTK]\d{1,4}(?![A-Z0-9])", re.IGNORECASE)


# A question cue and the relation or value its answer must contain.
QUESTION_FIELDS = tuple((re.compile(query), re.compile(answer)) for query, answer in (
    (r"出生日期|哪天出生|什么时候出生|生日", r"(?:出生|生日).{0,10}(?:\d|[一二三四五六七八九十]+月)|(?:\d|[一二三四五六七八九十]+月).{0,14}(?:出生|生日)"),
    (r"成绩|考了多少分", r"(?:成绩|得分|考了).{0,8}(?:\d|[一二三四五六七八九十百零两]+)|(?:\d|[一二三四五六七八九十百零两]+)\s*分"),
    (r"身份证号", r"(?<!\d)\d{17}[0-9Xx](?!\d)"),
    (r"密码", r"密码\s*(?:是|为|[:：])\s*\S+"),
    (r"叫什么|怎么称呼|名字(?:是|为|叫)", r"叫作?|名叫|名字(?:是|为)"),
    (r"通勤|上班方式|交通工具", r"(?:骑|坐|搭|开车|步行|乘).{0,24}(?:上班|通勤|公司)|(?:上班|通勤).{0,16}(?:地铁|开车|骑车|步行|公交)"),
    (r"缓解焦虑", r"(?:焦虑|不安|紧张).{0,16}(?:深呼吸|冥想|散步|听音乐)|(?:改善|缓解|减轻)(?:焦虑|不安|紧张)"),
    (r"照看植物", r"浇水|施肥|照看.{0,6}(?:花|植物)"),
    (r"什么运动", r"游泳|自由泳|跑步|跳绳|骑行|打球|锻炼"),
    (r"书.{0,8}(?:什么类型|什么题材|哪种类型)|(?:类型|题材)(?:是|为)(?:什么|啥)", r"科幻|推理|散文|小说|传记|诗集"),
    (r"记录想法", r"(?:写|记|录).{0,12}(?:灵感|笔记|想法)|(?:灵感|想法).{0,12}(?:写|记|录)"),
    (r"(?:演出|音乐会).{0,12}(?:哪|场地)", r"(?:演出|音乐会).{0,20}(?:礼堂|剧院|场馆|举办|举行)"),
    (r"哪层|几楼", r"[一二三四五六七八九十\d]+(?:楼|层)"),
    (r"负责人|负责(?:什么|啥|哪一部分)", r"(?:负责|负责人)(?![？?])"),
    (r"谁写的|作者是谁", r"作者(?:是|为)|由.{1,12}(?:写|著)|.{1,12}(?:写的|所著)"),
    (r"谁(?:做|负责)的|是谁(?:做|负责)的", r"(?:由|是).{1,16}(?:做|负责(?!人))|.{1,16}(?:做|负责(?!人))(?:了|的)"),
    (r"后来(?:怎么样|如何|怎么了)|最后(?:怎么样|如何|结果)|结果(?:怎么样|如何)|成功了吗|办成了吗",
     r"(?:最终|最后|后来)?(?:成功|失败|完成|结束|取消|撤回|通过|没通过|未通过|办成|没办成|回家|到达|离开|搬走|找到|丢失|丢了)"),
    (r"哪天休息", r"(?:周|星期)[一二三四五六日天].{0,8}(?:休息|歇业|关闭)"),
    (r"(?:什么|啥|哪种)茶|(?:喜欢|爱喝|喝不喝)[^？?]{0,12}(?:茶|乌龙|绿茶|红茶|白茶|花茶|普洱|龙井|铁观音)(?:吗|么)", r"(?:喜欢|爱|喝|戒).{0,8}(?:茶|乌龙|绿茶|红茶|白茶|花茶|普洱|龙井|铁观音)"),
    (r"住在(?:哪|什么)|住哪", r"(?:住在|居住于?|定居于?).{1,20}"),
    (r"(?<!住)(?:在哪(?:里|儿)|什么地方|哪个位置|位置(?:是|在哪))",
     r"(?:在|位于|放在|放到).{1,30}(?:里|内|上|下|边|旁|室|房|桌|窗|台|楼|层|柜|架|门|院|区|馆|店|场)"),
    (r"去哪.{0,4}上课", r"(?:去|在).{1,16}(?:上课|学画|学习|学琴)"),
    (r"(?:什么|啥|哪种)咖啡|(?:喜欢|爱喝|喝不喝)[^？?]{0,12}咖啡(?:吗|么)", r"(?:喜欢|爱|喝|戒).{0,8}咖啡"),
    (r"能吃花生", r"(?:吃|过敏).{0,8}花生|花生.{0,8}过敏"),
    (r"确认要去", r"(?:确认|确定|决定).{0,8}(?:去|前往).{1,15}"),
    (r"(?:做完|做了|完成).{0,6}绝育|绝育(?:手术)?(?:了|完|做完|完成|吗)",
     r"(?:已经|已|没|未|尚未|还没)(?:做完?|完成|接受)?(?:了)?绝育|"
     r"做完(?:了)?绝育|绝育(?:手术)?(?:已经|已|还没|尚未)?(?:完成|结束|做完|没做)"),
    (TICKET_STATUS_QUESTION,
     r"(?:已经|已|没|未|尚未|还没)(?:成功)?(?:取消|退)(?:了)?(?:这张)?(?:火车|高铁|动车)?票|"
     r"(?:退票|退款)(?:已|已经)?(?:成功|完成|到账)|(?:火车|高铁|动车)票(?:已|已经)退"),
    (r"疫苗.{0,12}(?:打|接种).{0,4}(?:了|吗)|(?:打|接种).{0,4}疫苗(?:了|完成|吗)",
     r"(?:已|已经|没|未|尚未|还没)(?:完成)?(?:打了?|接种了?).{0,6}疫苗|"
     r"疫苗(?:已|已经|还没|尚未|没|未)(?:打|接种)|(?:打了|接种了).{0,6}疫苗|"
     r"(?:疫苗)?接种(?:已|已经)?(?:完成|结束)"),
    (r"闭馆|关门(?:时间|时间是|几点)|几点关门|什么时候关门",
     r"(?:闭馆|关门|停止营业).{0,8}(?:[零一二两三四五六七八九十\d]+点|\d{1,2}[:：]\d{2})|"
     r"(?:[零一二两三四五六七八九十\d]+点(?:半|[一二三四五六七八九十\d]+分)?|\d{1,2}[:：]\d{2}).{0,8}(?:闭馆|关门|停止营业)"),
    (r"卖多少钱|(?:定价|售价|价格)(?:是多少|多少钱|是几元)",
     r"(?:定价|售价|价格|卖|售).{0,6}[一二两三四五六七八九十百千万\d].{0,8}(?:元|块)|[¥￥]\s*\d"),
))
PAST = re.compile(r"以前|过去|曾经|原来|从前|去年|前年|小时候|[年月天]前")
CURRENT = re.compile(r"现在|目前|如今|当前|眼下")
FIRST_PERSON = re.compile(r"^我(?!们|朋友|同事|妹妹|姐姐|弟弟|哥哥|妈妈|爸爸|家)")
POSSESSED_SUBJECT = re.compile(
    r"^(?:你(?:还)?记得)?我(?:家|的)(?:的)?"
    r"(?!出生日期|生日|成绩|名字|工作|通勤|喜好|偏好)"
    r"(?P<subject>[\u4e00-\u9fff]{1,8}?)"
    r"(?=的|现在|目前|最后|住|去|是否|确认|取消|已经|退票|在哪|喜欢|出生|生日|成绩|负责|工作|通勤|叫|名字|是|回来|做)"
)
QUESTION_FORM = re.compile(r"[？?]|(?:什么|哪[儿里天座层]|是否|能否|多少|怎么|是谁)")
NAMED_SUBJECT = re.compile(r"^(小[\u4e00-\u9fff])(?:现在|目前|最后|的|住|去|是否|确认|取消|已经|退票|在哪)")
GENERIC_SUBJECT = re.compile(
    r"^(?:你(?:还)?记得)?(?![这那我你它她他])([\u4e00-\u9fff]{2,4})"
    r"(?=现在|目前|最后|住|去|是否|确认|取消|已经|退票|在哪|喜欢|出生|生日|成绩|负责|工作|通勤|叫|名字|是|回来)"
)
TITLE = re.compile(r"《([^》]+)》")
SCOPED_PERSON = re.compile(
    r"^(?:你(?:还)?记得)?(?P<scope>[\u4e00-\u9fff]{0,18}"
    r"(?:部门|项目组|工作组|工作室|中心|门店|分店|校区|中学|小学|大学|公司|团队|项目|部|区|组|院|室))"
    r"的(?P<name>[\u4e00-\u9fff]{2,4}?)(?=住|搬|负责|管|过生日|生日|出生|考|在哪|工作|喜欢|什么时候|现在|目前)"
)
PLACE = re.compile(r"^(?:你(?:还)?记得)?([\u4e00-\u9fff]{1,20}?(?:图书馆|博物馆|工作室|诊所|分店))的?")
PART = re.compile(r"第\s*([一二两三四五六七八九十百零〇0-9]+)\s*([卷册部集期])")
CURRENT_STATE = re.compile(r"喜欢|偏好|住|定居|上班|上课|工作|通勤|还有|还在|还每|仍|在用|每周|每天")
LOOKING_BACK = re.compile(r"(?:想起|记得|回忆|回想|忆起)")
SENTENCE_BOUNDARY = re.compile(r"[。！？!?；;\n]+")
CLAUSE_BOUNDARY = re.compile(r"[，,]+")
PROJECT_ID = r"[A-Z0-9][A-Z0-9_.-]*"
PROJECT_NAME = rf"(?:{PROJECT_ID}|[\u4e00-\u9fff]{{1,16}}?)"
LABELLED_NAME = rf"(?:{PROJECT_ID}|[\u4e00-\u9fff]{{1,16}}?(?=\s|的|已|校验码|$))"
PROJECT_LABEL = rf"(?:项目\s*(?={PROJECT_ID})|项目\s+)"
PROJECT_REFERENCE = (
    rf"{PROJECT_LABEL}(?P<labelled>{LABELLED_NAME})|"
    rf"(?P<named>{PROJECT_NAME})\s*项目(?!\s*{PROJECT_ID}|组)"
)
PROJECT_MENTION = re.compile(PROJECT_REFERENCE, re.IGNORECASE)
CHECKSUM_QUESTION = re.compile(
    rf"(?:{PROJECT_REFERENCE}|(?P<bare>{PROJECT_ID}))\s*的?\s*校验码",
    re.IGNORECASE,
)
LEADING_PROJECT_ID = re.compile(rf"^\s*({PROJECT_ID})(?=\s+|[，,])", re.IGNORECASE)
CHECKSUM_VALUE = re.compile(
    r"校验码\s*(?:是|为|[:：])\s*[\"“「『]?(?P<value>[\w][\w./-]{0,63})[\"”」』]?\s*$"
)
CHECKSUM_PLACEHOLDER = re.compile(
    r"^(?:待定|未定|暂无|未知|待确认|未提供|未分配|未生成|不详)|^(?:TBD|TBA|N/?A|NONE|NULL|UNKNOWN)$",
    re.IGNORECASE,
)


def _part_key(part: re.Match[str]) -> tuple[int | str, str]:
    ordinal, unit = part.groups()
    if ordinal.isdecimal():
        return int(ordinal), unit
    # Support common Chinese ordinals without collapsing an unrecognized one.
    number = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if ordinal in number:
        return number[ordinal], unit
    if ordinal.count("十") == 1:
        tens, rest = ordinal.split("十")
        if (not tens or tens in number) and (not rest or rest in number):
            return number.get(tens, 1) * 10 + number.get(rest, 0), unit
    return ordinal, unit


def _current_clauses(text: str) -> list[str]:
    clauses = [clause.strip() for clause in CLAUSE_BOUNDARY.split(text) if clause.strip()]
    result = []
    for index, clause in enumerate(clauses):
        if CURRENT.fullmatch(clause) and index + 1 < len(clauses):
            clause += clauses[index + 1]
        if CURRENT.search(clause) and not PAST.search(clause) and not LOOKING_BACK.search(clause):
            result.append(clause)
    return result


def _matches_subject(query: str, statement: str) -> bool:
    spoken = CURRENT.sub("", statement, count=1).lstrip("，, ")
    question = CURRENT.sub("", query, count=1).lstrip("，, ")
    # A leading past-time adverb is not part of the speaker's name.
    spoken_past = PAST.match(spoken)
    if spoken_past:
        spoken = spoken[spoken_past.end():].lstrip("，, ")
    question_past = PAST.match(question)
    if question_past:
        question = question[question_past.end():].lstrip("，, ")
    possessed = POSSESSED_SUBJECT.match(question)
    if possessed:
        subject = re.escape(possessed["subject"])
        return re.match(rf"我(?:家|的)(?:的)?{subject}(?:的)?", spoken) is not None
    if FIRST_PERSON.match(question) and re.search(
        r"喜欢|到底|住在|能吃|通勤|上班|工作|名字|生日|出生|成绩|负责|叫|回来", query,
    ):
        if not FIRST_PERSON.match(spoken):
            return False
    scoped = SCOPED_PERSON.match(question)
    if scoped:
        subject = re.escape(scoped["scope"]) + r"\s*的?\s*" + re.escape(scoped["name"])
        if not re.search(subject, statement):
            return False
    for pattern in (NAMED_SUBJECT, GENERIC_SUBJECT, TITLE, PLACE):
        match = pattern.search(question)
        if match and match[1] not in statement:
            return False
    return True


def _matches_ticket_occurrence(query: str, statement: str) -> bool:
    asked_times = {time.replace("号", "日") for time in TICKET_TIMES.findall(query)}
    recorded_times = {time.replace("号", "日") for time in TICKET_TIMES.findall(statement)}
    asked_trains = set(TRAIN_NUMBER.findall(query.upper()))
    recorded_trains = set(TRAIN_NUMBER.findall(statement.upper()))
    if asked_trains and asked_trains != recorded_trains:
        return False
    if asked_times:
        return asked_times == recorded_times
    # An unspecified question cannot be answered by a dated past instance.
    return not recorded_times and not PAST.search(statement)


def _checksum_statements(query: str, statements: list[str]) -> list[str]:
    asked = CHECKSUM_QUESTION.search(query)
    if not asked:
        return []
    project = next(name.casefold() for name in asked.groups() if name is not None)
    matched = []
    for statement in statements:
        clauses = CLAUSE_BOUNDARY.split(statement)
        owners = []
        for clause in clauses:
            names = {(match["labelled"] or match["named"]).casefold()
                     for match in PROJECT_MENTION.finditer(clause)}
            mention = CHECKSUM_QUESTION.search(clause)
            if mention and mention["bare"]:
                names.add(mention["bare"].casefold())
            owners.append(names - {"该", "此", "这个", "那个"})
        # A leading identifier also identifies the project in older imported notes.
        leading = LEADING_PROJECT_ID.match(statement)
        if leading and leading[1].casefold() == project:
            owners[0].add(project)
        mentioned = set().union(*owners)
        for clause, local in zip(clauses, owners):
            if (local or mentioned) != {project}:
                continue
            answer = CHECKSUM_VALUE.search(clause)
            if answer and not CHECKSUM_PLACEHOLDER.search(answer["value"].rstrip(".")):
                matched.append(statement)
                break
    return matched


def evidence_exclusion(query: str, memory: Memory) -> str | None:
    """Return the reason a single candidate cannot support this question."""
    if memory.is_context_only or memory.source_type in {SourceType.DREAM.value, SourceType.HYPOTHESIS.value}:
        return "source_context_only"
    text = memory.assertion_text
    kind = classify_dialogue(text).kind
    if QUESTION_FORM.search(text) or kind not in {"statement", "conditional"}:
        return "not_an_assertion"
    if kind == "conditional" and re.match(r"^(?:只要|只有|除非|在)", text.strip()):
        return "condition_unverified"
    statements = [part.strip() for part in SENTENCE_BOUNDARY.split(text) if part.strip()]
    if CURRENT.search(query) and CURRENT_STATE.search(query):
        # The database creation date tells us when a record was written, not
        # when an undated assertion applies. Require a current-state assertion.
        statements = [clause for statement in statements for clause in _current_clauses(statement)]
        if not statements:
            return "historical_state" if PAST.search(text) else "current_time_unverified"
    elif PAST.search(query) and CURRENT_STATE.search(query):
        statements = [part for part in statements if PAST.search(part)]
        if not statements:
            return "past_time_unverified"
    asks_checksum = "校验码" in query
    if asks_checksum:
        statements = _checksum_statements(query, statements)
        if not statements:
            return "attribute_missing"
    else:
        statements = [statement for statement in statements if _matches_subject(query, statement)]
        if not statements:
            return "subject_unverified"
    part = PART.search(query)
    if part:
        expected = _part_key(part)
        statements = [statement for statement in statements
                      if {_part_key(found) for found in PART.finditer(statement)} == {expected}]
        if not statements:
            return "part_unverified"
    fields = [answer for cue, answer in QUESTION_FIELDS if cue.search(query)]
    if not fields and not asks_checksum:
        return "attribute_missing"
    if TICKET_STATUS_QUESTION.search(query):
        statements = [
            statement for statement in statements if _matches_ticket_occurrence(query, statement)
        ]
        if not statements:
            return "event_reference_unverified"
    if not any(all(answer.search(statement) for answer in fields) for statement in statements):
        return "attribute_missing"
    return None
