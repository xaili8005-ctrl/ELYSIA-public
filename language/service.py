"""组件边界校验与保守降级；不吞掉错误后将未解析输入当作事实。"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING

from core.utils import contains_any, truncate

from language.contracts import (
    ContextProvider, ExpressionPlan, ExpressionPolicy, LanguageAnalysis,
    LanguageAnalyzer, LanguageClaim, PersonaView, TurnContext, TurnRequest,
    TurnMessage,
)
from language.expression import DefaultExpressionPolicy
from language.rules import QUESTION_WORDS, RulesLanguageAnalyzer, memory_payload_start
from language.recent_recall import recent_recall_analysis
from language.chat_recall import is_time_recall

if TYPE_CHECKING:
    from cognition.cognition_engine import CognitionResult

CLAIM_KINDS = frozenset({
    "statement", "hypothesis", "reported", "conditional", "uncertain",
    "non_assertion", "correction", "unparsed", "question",
})


class LanguageServices:
    def __init__(
        self, context_provider: ContextProvider, analyzer: LanguageAnalyzer | None = None,
        expression_policy: ExpressionPolicy | None = None,
    ) -> None:
        self.context_provider = context_provider
        self.analyzer = analyzer if analyzer is not None else RulesLanguageAnalyzer()
        self.expression_policy = expression_policy if expression_policy is not None else DefaultExpressionPolicy()

    def context(self, request: TurnRequest) -> TurnContext:
        try:
            result = self.context_provider.build(request)
            if not isinstance(result, TurnContext) or result.request != request:
                raise ValueError("context_request_mismatch")
            if not isinstance(result.history, tuple) or not all(
                isinstance(item, TurnMessage) and item.role in {"user", "assistant"}
                and isinstance(item.content, str) and isinstance(item.memory_ids, tuple)
                and all(isinstance(memory_id, str) for memory_id in item.memory_ids)
                for item in result.history
            ):
                raise ValueError("invalid_context_history")
            return result
        except Exception:
            return TurnContext(request, history_available=False, warnings=("context_unavailable",))

    def analyze(self, context: TurnContext) -> LanguageAnalysis:
        start = memory_payload_start(context.request.text)
        if context.recall_from_quote:
            text = context.request.text
            return LanguageAnalysis(
                context.request, (LanguageClaim(text, text, 0, len(text), kind="question"),),
                is_question=True, understanding=text, retrieval_query=text,
                provider="local-quote-recall", refers_to_memory=True,
            )
        if start is None and is_time_recall(context.request.text):
            return RulesLanguageAnalyzer().analyze(context)
        recall = recent_recall_analysis(context) if start is None else None
        if recall is not None:
            return recall
        if start is not None and not context.request.text[start:].strip("。！？!? "):
            return RulesLanguageAnalyzer().analyze(context)
        payload_context = context
        if start is not None:
            payload_context = replace(
                context, request=replace(context.request, text=context.request.text[start:]),
            )
        try:
            result = self.analyzer.analyze(payload_context)
            self._validate(result, payload_context.request)
            if result.recent_recall is not None:
                raise ValueError("only_local_history_can_resolve_recall")
            if result.degraded:
                return self._unparsed(context, "analysis_degraded")
            if start is not None:
                claims = tuple(
                    replace(
                        claim, source_start=claim.source_start + start,
                        source_end=claim.source_end + start,
                        kind="question" if result.is_question and claim.kind == "statement" else claim.kind,
                    )
                    for claim in result.claims
                )
                if all(claim.kind == "unparsed" for claim in claims):
                    payload = payload_context.request.text
                    claims = (LanguageClaim(
                        payload, payload, start, len(context.request.text), kind="unparsed", speaker="unknown",
                    ),)
                result = replace(result, request=context.request, claims=claims)
            return result
        except Exception:
            # 异常文本可能含请求或凭证，不向日志/前端转发原始异常。
            return self._unparsed(context, "analysis_unavailable_or_invalid")

    @staticmethod
    def _validate(result: LanguageAnalysis, request: TurnRequest) -> None:
        if not isinstance(result, LanguageAnalysis) or result.request != request:
            raise ValueError("analysis_request_mismatch")
        if not isinstance(result.claims, tuple) or not result.claims or len(result.claims) > 32:
            raise ValueError("invalid_claims")
        for claim in result.claims:
            if not isinstance(claim, LanguageClaim) or claim.kind not in CLAIM_KINDS:
                raise ValueError("invalid_claim")
            if not all(isinstance(value, str) for value in (
                claim.text, claim.source_text, claim.speaker, claim.reported_by,
                claim.condition, claim.time_reference, claim.polarity, claim.subject,
            )):
                raise ValueError("invalid_claim_fields")
            if type(claim.source_start) is not int or type(claim.source_end) is not int:
                raise ValueError("invalid_source_offsets")
            if not 0 <= claim.source_start < claim.source_end <= len(request.text):
                raise ValueError("invalid_source_span")
            if request.text[claim.source_start:claim.source_end] != claim.source_text:
                raise ValueError("source_mismatch")
            if not claim.text or not math.isfinite(claim.extraction_confidence) or not 0 <= claim.extraction_confidence <= 1:
                raise ValueError("invalid_claim_value")
            if claim.polarity not in {"unknown", "positive", "negative"}:
                raise ValueError("invalid_polarity")
        if not isinstance(result.is_question, bool) or not isinstance(result.refers_to_memory, bool):
            raise ValueError("invalid_intent")
        if not isinstance(result.correction_candidates, tuple) or not all(
            isinstance(item, str) and item for item in result.correction_candidates
        ):
            raise ValueError("invalid_correction_candidates")
        if not isinstance(result.understanding, str) or not isinstance(result.provider, str):
            raise ValueError("invalid_analysis_fields")
        if not isinstance(result.clarifications, tuple) or not all(isinstance(item, str) for item in result.clarifications):
            raise ValueError("invalid_clarifications")
        if result.resolved_question is not None and (
            not isinstance(result.resolved_question, str) or not result.resolved_question.strip()
            or len(result.resolved_question) > 4096 or not result.is_question
        ):
            raise ValueError("invalid_resolved_question")
        if not isinstance(result.retrieval_query, str) or len(result.retrieval_query) > max(4096, len(request.text)):
            raise ValueError("invalid_query")

    @staticmethod
    def _unparsed(context: TurnContext, error_code: str) -> LanguageAnalysis:
        text = context.request.text
        return LanguageAnalysis(
            request=context.request,
            claims=(LanguageClaim(text, text, 0, len(text), kind="unparsed", speaker="unknown"),),
            is_question=contains_any(text, QUESTION_WORDS),
            understanding=truncate(text, 120), retrieval_query=text,
            provider="rules-fallback", degraded=True, error_code=error_code,
            clarifications=("语言解析未完成；需结合原文确认指代、条件和说话者。",),
        )

    def expression(
        self, context: TurnContext, analysis: LanguageAnalysis,
        cognition: CognitionResult, persona: PersonaView,
    ) -> ExpressionPlan:
        try:
            result = self.expression_policy.plan(context, analysis, cognition, persona)
            if not isinstance(result, ExpressionPlan) or not isinstance(result.instructions, tuple):
                raise ValueError("invalid_expression_plan")
            if not result.instructions or not all(isinstance(item, str) for item in result.instructions):
                raise ValueError("invalid_expression_instructions")
            return result
        except Exception:
            return replace(
                DefaultExpressionPolicy().plan(context, analysis, cognition, persona), degraded=True,
            )

    @staticmethod
    def correction_target(context: TurnContext, analysis: LanguageAnalysis) -> str | None:
        if (not context.history_available or analysis.clarifications or analysis.is_question or not context.history
                or len(analysis.claims) != 1 or analysis.claims[0].kind != "correction"):
            return None
        previous = context.history[-1]
        if previous.role == "assistant" and len(previous.memory_ids) == 1:
            memory_id = previous.memory_ids[0]
            if analysis.correction_candidates in ((), (memory_id,)):
                return memory_id
        return None
