"""文字链路的不可变数据与依赖契约。

提取置信度只描述解析把握，不是事实可信度。分析器不得写记忆或修改人格。
StructuredExtractor 允许替换结构化模型客户端，默认规则路径不调用该接口。
适配器必须在其网络客户端落实 timeout_seconds 和 max_retries。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from cognition.cognition_engine import CognitionResult


@dataclass(frozen=True, slots=True)
class TurnRequest:
    text: str
    conversation_id: str = "default"
    message_id: str | None = None
    allow_group_memory_recall: bool = False


@dataclass(frozen=True, slots=True)
class TurnMessage:
    message_id: str
    role: str
    content: str
    created_at: str
    memory_ids: tuple[str, ...] = ()
    content_truncated: bool = False
    quote_status: str | None = None


@dataclass(frozen=True, slots=True)
class TurnContext:
    request: TurnRequest
    history: tuple[TurnMessage, ...] = ()
    history_truncated: bool = False
    history_available: bool = True
    warnings: tuple[str, ...] = ()
    reference_at: str | None = None
    chat_recall: dict[str, Any] | None = None
    quoted_message: dict[str, Any] | None = None
    recall_from_quote: bool = False
    recall_query_text: str | None = None
    chat_query_attempted: bool = False
    private_events: tuple[TurnMessage, ...] = ()

    def messages(self) -> list[dict[str, str]]:
        return [{"role": item.role, "content": item.content} for item in self.history]


@dataclass(frozen=True, slots=True)
class LanguageClaim:
    """speaker 是本轮发言者，reported_by 是报告者，subject 是主张归属。"""
    text: str
    source_text: str
    source_start: int
    source_end: int
    kind: str = "statement"
    speaker: str = "user"
    reported_by: str = ""
    condition: str = ""
    time_reference: str = ""
    polarity: str = "unknown"
    extraction_confidence: float = 0.5
    subject: str = "unknown"


@dataclass(frozen=True, slots=True)
class RecentRecall:
    reply: str
    message: TurnMessage | None = None
    needs_clarification: bool = False
    quote: str = ""


@dataclass(frozen=True, slots=True)
class LanguageAnalysis:
    request: TurnRequest
    claims: tuple[LanguageClaim, ...]
    is_question: bool = False
    understanding: str = ""
    retrieval_query: str = ""
    clarifications: tuple[str, ...] = ()
    provider: str = "rules"
    degraded: bool = False
    error_code: str | None = None
    # 纠正候选只作为线索，不能越过同会话定位与记忆写入校验。
    correction_candidates: tuple[str, ...] = ()
    refers_to_memory: bool = False
    recent_recall: RecentRecall | None = None
    resolved_question: str | None = None


@dataclass(frozen=True, slots=True)
class PersonaView:
    prompt: str
    dominant_emotion: str


@dataclass(frozen=True, slots=True)
class ExpressionPlan:
    instructions: tuple[str, ...]
    objective: str = "respond"
    provider: str = "default"
    degraded: bool = False


class ContextProvider(Protocol):
    def build(self, request: TurnRequest) -> TurnContext: ...


class LanguageAnalyzer(Protocol):
    def analyze(self, context: TurnContext) -> LanguageAnalysis: ...


class ExpressionPolicy(Protocol):
    def plan(
        self, context: TurnContext, analysis: LanguageAnalysis,
        cognition: CognitionResult, persona: PersonaView,
    ) -> ExpressionPlan: ...


class StructuredExtractor(Protocol):
    def extract(
        self, context: TurnContext, schema: dict[str, Any], *,
        timeout_seconds: float, max_retries: int,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class RetrievalCandidate:
    memory_id: str
    content: str
    summary: str
    score: float
    relevance: float


@dataclass(frozen=True, slots=True)
class RerankScore:
    memory_id: str
    score: float


class MemoryReranker(Protocol):
    def rerank(
        self, query: str, candidates: tuple[RetrievalCandidate, ...],
    ) -> tuple[RerankScore, ...]: ...
