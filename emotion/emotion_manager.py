"""情绪与内部状态系统（说明书 7 节；手册 4.1 八维，R2 迁移方案 a）。

基础八维（存储与演化）：愉悦度/唤醒度/压力/安全感/亲密倾向/好奇心/
挫折感/自主感。
精力/注意力/动机不再独立存储，作为派生属性（@property）由八维计算，
下游接口（MotivationState/AttentionState/检索广度/睡眠疲劳）不变。
情绪可以影响记忆检索权重、注意力分配与解释倾向，
但本模块不提供任何修改原始记忆内容的方法。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, TYPE_CHECKING

from config.personality_config import BASELINE_EMOTION
from config.settings import EMOTION_HALF_LIFE_SECONDS
from core.utils import clamp, contains_any, json_dumps, json_loads, new_id, now, now_iso, parse_iso
from language.rules import QUESTION_WORDS
from memory.dialogue_context import classify_dialogue
from storage.database import Database

if TYPE_CHECKING:
    from language.contracts import LanguageAnalysis, TurnContext

_QUOTE = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"')
_NEGATED_EMOTION = re.compile(
    r"(?:并非|从未|没有|不再|不太|不怎么|没那么|不|没)(?:觉得|感到|很|太|那么)?"
    r"(?:非常生气|无法忍受|生气|愤怒|害怕|恐惧|不安|难过|悲伤|伤心|痛苦|崩溃|绝望|"
    r"喜欢|开心|讨厌|失望|疲惫|累|困)"
)
_REPORTED_EMOTION = re.compile(
    r"^(?:据[^，。]{1,12}说|听说|我听[^，。]{1,12}说|[^，。]{1,12}告诉我|"
    r"(?:书里|电影里|文章里|台词里).{0,8}(?:说|写|提到))"
)
_OTHER_PERSON = re.compile(
    r"^(?:他|她|他们|她们|小[\u4e00-\u9fff]|我(?:的)?(?:朋友|同事|妹妹|姐姐|弟弟|哥哥|妈妈|爸爸))"
    r"(?:今天|昨天|现在|刚才|最近|看起来)?(?:感觉|感到|觉得|很|特别|有点|好像|非常|害怕|生气|难过|开心)"
)
_INTIMACY_CUES = ("抱抱", "陪伴", "安心", "有你在", "放心", "想你", "贴贴", "蹭蹭", "陪着", "早安", "晚安", "摸摸")
_REST_CUES = ("睡好了", "放松", "舒坦", "缓过来了", "松了口气", "舒服", "惬意")
_NEGATED_RECOVERY = re.compile(
    r"(?:并非|并未|从未|没有|不再|不太|不怎么|不|没)(?:觉得|感到|很|太)?(?:"
    + "|".join(_INTIMACY_CUES + _REST_CUES)
    + ")"
)

# 手册 4.1 八维（独立变化，不合并为单一"开心值"）
DIMENSIONS = (
    "valence", "arousal", "stress", "security",
    "intimacy", "curiosity", "frustration", "autonomy",
)

EVENT_DELTAS: dict[str, dict[str, float]] = {
    "praise": {"valence": 0.25, "arousal": 0.12, "stress": -0.08,
               "intimacy": 0.10, "autonomy": 0.05, "frustration": -0.10, "security": 0.08},
    "conflict": {"valence": -0.22, "arousal": 0.18, "stress": 0.22,
                 "frustration": 0.15},
    "fear": {"valence": -0.25, "arousal": 0.22, "stress": 0.28,
             "security": -0.18},
    "sadness": {"valence": -0.28, "arousal": -0.12, "stress": 0.20,
                "security": -0.08, "autonomy": -0.06},
    "success": {"valence": 0.20, "autonomy": 0.18, "stress": -0.10,
                "curiosity": 0.06, "frustration": -0.15, "security": 0.06},
    "failure": {"valence": -0.18, "stress": 0.16, "frustration": 0.20,
                "autonomy": -0.10},
    "novelty": {"arousal": 0.14, "curiosity": 0.18, "valence": 0.05},
    "rest": {"stress": -0.20, "security": 0.08, "arousal": -0.10, "frustration": -0.12},
    "fatigue": {"valence": -0.10, "stress": 0.14, "arousal": -0.08,
                "security": -0.05},
    "dream_negative": {"valence": -0.20, "stress": 0.18, "security": -0.10},
    "dream_positive": {"valence": 0.22, "stress": -0.12, "intimacy": 0.06},
    "loneliness": {"valence": -0.15, "intimacy": -0.15, "stress": 0.10,
                   "security": -0.08},
    "intimacy": {"valence": 0.18, "intimacy": 0.20, "stress": -0.10,
                 "security": 0.08, "frustration": -0.08},
    "neutral": {},
}


@dataclass(slots=True)
class EmotionState:
    valence: float = 0.15
    arousal: float = 0.35
    stress: float = 0.20
    security: float = 0.55
    intimacy: float = 0.45
    curiosity: float = 0.55
    frustration: float = 0.20
    autonomy: float = 0.55

    @classmethod
    def baseline(cls, values: dict[str, float] | None = None) -> "EmotionState":
        source = {**BASELINE_EMOTION, **(values or {})}
        return cls(**{dim: clamp(source.get(dim, 0.5)) for dim in DIMENSIONS})

    def apply(self, deltas: dict[str, float]) -> None:
        for dim, delta in deltas.items():
            if dim in DIMENSIONS:
                setattr(self, dim, clamp(getattr(self, dim) + delta))

    def toward(self, target: "EmotionState", rate: float) -> None:
        for dim in DIMENSIONS:
            current = getattr(self, dim)
            goal = getattr(target, dim)
            setattr(self, dim, clamp(current + (goal - current) * rate))

    def to_dict(self) -> dict[str, float]:
        return {dim: round(getattr(self, dim), 4) for dim in DIMENSIONS}

    # ---- 派生状态（不存储，由八维计算；下游接口保持不变） ----
    @property
    def energy(self) -> float:
        """精力：正效价 + 高自主 + 有安全感 - 压力与挫折。"""
        return clamp(0.50 + 0.5 * self.valence + 0.3 * self.autonomy
                     + 0.3 * self.security - 0.6 * self.stress
                     - 0.5 * self.frustration)

    @property
    def attention(self) -> float:
        """注意力：适度唤醒 + 好奇，被压力挤占。"""
        return clamp(0.50 + 0.5 * (self.arousal - 0.35)
                     + 0.4 * self.curiosity - 0.5 * self.stress
                     + 0.2 * self.valence)

    @property
    def motivation(self) -> float:
        """动机：自主感与正效价驱动，被挫折感削弱。"""
        return clamp(0.50 + 0.3 * self.valence + 0.35 * self.autonomy
                     - 0.4 * self.frustration - 0.15 * self.stress
                     + 0.10 * self.intimacy)

    @property
    def dominant(self) -> str:
        # 负面状态优先判定：效价下降但压力升高的组合（如愤怒），
        # 不能因效价绝对值仍偏正就被标为「愉快/兴奋」。
        if self.stress >= 0.60:
            return "紧张/压力"
        if self.frustration >= 0.65:
            return "受挫"
        if self.valence <= 0.05:
            return "低落"
        if self.valence >= 0.55 and self.arousal >= 0.55:
            return "愉快/兴奋"
        if self.energy <= 0.30:
            return "疲惫"
        if self.attention >= 0.75:
            return "专注"
        return "平静"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EmotionState":
        # 兼容旧六维数据：旧键（energy/attention/motivation）忽略，
        # 由八维重新派生；缺失的基础维回退基线值。
        return cls(**{dim: clamp(float(data.get(dim, BASELINE_EMOTION[dim])))
                      for dim in DIMENSIONS})


class EmotionHistory:
    def __init__(self, db: Database, subject_id: str) -> None:
        self.db = db
        self.subject_id = subject_id

    def record(self, event_type: str, deltas: dict[str, float], state: EmotionState) -> None:
        self.db.execute(
            """
            INSERT INTO emotion_history
            (event_id, subject_id, event_type, delta_json, state_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("emo"), self.subject_id, event_type,
                json_dumps(deltas), json_dumps(state.to_dict()), now_iso(),
            ),
        )

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM emotion_history WHERE subject_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (self.subject_id, limit),
        )
        return [
            {
                "event_type": row["event_type"],
                "deltas": json_loads(row["delta_json"], {}),
                "state": json_loads(row["state_json"], {}),
                "created_at": row["created_at"],
            }
            for row in rows
        ]


class MotivationState:
    def __init__(self, state: EmotionState) -> None:
        self.state = state

    def level(self) -> float:
        return clamp(self.state.motivation * 0.6 + self.state.energy * 0.4)

    def should_rest(self) -> bool:
        return self.state.energy < 0.25 and self.state.stress > 0.55


class AttentionState:
    def __init__(self, state: EmotionState) -> None:
        self.state = state

    def retrieval_breadth(self) -> int:
        if self.state.attention >= 0.75:
            return 8
        if self.state.attention <= 0.35:
            return 3
        return 5

    def focus_weight(self) -> float:
        return 0.8 + self.state.attention * 0.4


class EmotionMemoryBridge:
    """情绪与记忆的双向影响：只调整检索权重，不改写记忆原文。"""

    def __init__(self, emotion: "EmotionManager") -> None:
        self.emotion = emotion

    def adjust_retrieval(self, base_score: float, memory_emotion: float) -> float:
        state = self.emotion.current()
        # 情绪显著度高、当前唤醒度高的记忆更容易被检索到。
        salience = clamp(memory_emotion) * (0.5 + state.arousal * 0.5)
        return base_score * (1.0 + 0.20 * salience)

    def emotional_salience(self, event_intensity: float) -> float:
        return clamp(event_intensity * (0.6 + self.emotion.current().arousal * 0.4))


class EmotionManager:
    def __init__(
        self, db: Database, subject_id: str = "elysia", *,
        half_life_seconds: float = EMOTION_HALF_LIFE_SECONDS,
        now_fn: Callable[[], datetime] = now,
    ) -> None:
        self.db = db
        self.subject_id = subject_id
        self.baseline = EmotionState.baseline()
        self.history = EmotionHistory(db, subject_id)
        self._half_life_seconds = half_life_seconds if half_life_seconds > 0 else EMOTION_HALF_LIFE_SECONDS
        self._now = now_fn
        self._load()
        self.bridge = EmotionMemoryBridge(self)

    def _load(self) -> None:
        row = self.db.query_one(
            "SELECT state_json, created_at FROM emotion_states WHERE subject_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (self.subject_id,),
        )
        if row:
            self._state = EmotionState.from_dict(json_loads(row["state_json"], {}))
            self._updated_at = parse_iso(row["created_at"])
        else:
            self._persist(replace(self.baseline), self._now())

    def _persist(
        self, state: EmotionState, updated_at: datetime,
        event: tuple[str, dict[str, float]] | None = None,
    ) -> EmotionState:
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO emotion_states (subject_id, state_json, dominant, created_at) "
                "VALUES (?, ?, ?, ?)",
                (self.subject_id, json_dumps(state.to_dict()), state.dominant, updated_at.isoformat()),
            )
            if event is not None:
                self.history.record(event[0], event[1], state)
        self._state = state
        self._updated_at = updated_at
        return state

    def _elapsed_rate(self, updated_at: datetime, minimum_seconds: float = 0) -> float:
        elapsed = (updated_at - self._updated_at).total_seconds()
        if elapsed <= 0 or elapsed < minimum_seconds:
            return 0.0
        return 1.0 - 0.5 ** (elapsed / self._half_life_seconds)

    def decay_to_now(self) -> EmotionState:
        with self.db.locked():
            updated_at = self._now()
            rate = self._elapsed_rate(updated_at)
            change = max(abs(getattr(self._state, dim) - getattr(self.baseline, dim)) for dim in DIMENSIONS)
            if change * rate < 1e-4:
                return self._state
            state = replace(self._state)
            state.toward(self.baseline, rate)
            return self._persist(state, updated_at)

    def current(self) -> EmotionState:
        return self._state

    def describe(self) -> dict[str, Any]:
        state = self._state
        return {
            "dimensions": state.to_dict(),
            "dominant": state.dominant,
            "motivation": round(MotivationState(state).level(), 3),
            "should_rest": MotivationState(state).should_rest(),
            "attention_breadth": AttentionState(state).retrieval_breadth(),
        }

    @staticmethod
    def infer_event(text: str) -> tuple[str, float]:
        # 情绪词表按强度排序检测：强负面词（愤怒/害怕）优先于弱冲突词，
        # 避免用户激烈情绪被误判为普通冲突或中性。
        intense = text.count("！") + text.count("!") >= 2
        boost = 0.1 if intense else 0.0

        if contains_any(text, ["非常生气", "愤怒", "气死", "暴怒", "无法忍受", "气炸", "受不了", "烦死了", "太过分"]):
            return "conflict", min(1.0, 0.9 + boost)
        if contains_any(text, ["害怕", "恐惧", "怕死", "惊恐", "不安", "吓死", "好怕", "担心死", "发慌"]):
            return "fear", min(1.0, 0.8 + boost)
        if contains_any(text, ["难过", "悲伤", "伤心", "痛苦", "崩溃", "绝望", "委屈", "想哭", "心碎", "郁闷", "难受", "失落", "好丧"]):
            return "sadness", min(1.0, 0.8 + boost)
        if contains_any(text, ["谢谢", "喜欢", "很棒", "厉害", "温暖", "开心", "真好", "太好了", "可爱", "贴心", "高兴", "快乐", "哈哈", "嘿嘿", "嘻嘻", "好耶", "太棒了"]):
            return "praise", min(1.0, 0.7 + boost)
        if contains_any(text, ["生气", "讨厌", "错误", "不对", "冲突", "失望", "无语", "不满", "糟糕", "烦人"]):
            return "conflict", min(1.0, 0.6 + boost)
        if contains_any(text, ["成功", "完成", "做到", "通过", "搞定", "顺利", "赢了", "解决了", "没问题"]):
            return "success", min(1.0, 0.6 + boost)
        if contains_any(text, ["失败", "报错", "不行", "挂了", "崩了", "出错", "没用", "白费"]):
            return "failure", min(1.0, 0.5 + boost)
        if contains_any(text, _INTIMACY_CUES + _REST_CUES):
            if contains_any(text, QUESTION_WORDS):
                return "neutral", 0.2
            cleaned = _NEGATED_RECOVERY.sub(" ", text)
            if contains_any(cleaned, _INTIMACY_CUES):
                return "intimacy", min(1.0, 0.6 + boost)
            if contains_any(cleaned, _REST_CUES):
                return "rest", min(1.0, 0.6 + boost)
        if contains_any(text, ["好奇", "新鲜", "有趣", "为什么", "哇", "居然", "原来如此", "有意思", "神奇", "没想到"]):
            return "novelty", min(1.0, 0.5 + boost)
        if contains_any(text, ["累", "困", "休息", "睡", "疲惫", "没精神", "熬夜", "乏"]):
            return "fatigue", min(1.0, 0.4 + boost)
        return "neutral", 0.2

    def apply_event(
        self, event_type: str, intensity: float = 0.5
    ) -> EmotionState:
        deltas = {
            key: value * (0.5 + clamp(intensity))
            for key, value in EVENT_DELTAS.get(event_type, {}).items()
        }
        with self.db.locked():
            updated_at = self._now()
            state = replace(self._state)
            state.toward(self.baseline, self._elapsed_rate(updated_at, minimum_seconds=60))
            if event_type == "neutral":
                state.toward(self.baseline, 0.03)
            state.apply(deltas)
            return self._persist(state, updated_at, (event_type, deltas))

    def apply_from_text(self, text: str) -> EmotionState:
        event, intensity = self.infer_event(text)
        return self.apply_event(event, intensity)

    def apply_from_dialogue(self, context: "TurnContext", analysis: "LanguageAnalysis") -> EmotionState:
        """Run emotion cues only on text attributable to the current turn."""
        if analysis.request != context.request:
            raise ValueError("analysis_request_mismatch")
        if analysis.degraded or analysis.is_question:
            return self.apply_event("neutral", 0.2)
        eligible = []
        for claim in analysis.claims:
            if claim.kind != "statement" or claim.subject not in {"user", "unknown"}:
                continue
            text = _QUOTE.sub(" ", claim.source_text)
            for part in re.split(r"[。！？；!?;\n]+", text):
                part = part.strip()
                if (classify_dialogue(part).kind != "statement" or _REPORTED_EMOTION.match(part)
                        or _OTHER_PERSON.match(part)):
                    continue
                eligible.append(_NEGATED_EMOTION.sub(" ", part))
        return self.apply_from_text(" ".join(eligible))

    def decay(self, rate: float = 0.08) -> EmotionState:
        with self.db.locked():
            state = replace(self._state)
            state.toward(self.baseline, rate)
            return self._persist(state, self._now())

    def regulate(self, mode: str = "natural") -> EmotionState:
        """情绪调节由主体自主选择；这里只改变内部状态，不改写记忆。"""
        mapping = {
            "natural": 0.06,
            "calm": 0.18,
            "reflect": 0.12,
            "avoid": 0.03,
        }
        return self.decay(mapping.get(mode, 0.06))
