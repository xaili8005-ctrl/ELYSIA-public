"""模型适配器层（说明书 30、31 节）。

统一请求/输出格式，隔离模型供应商；没有 API Key 时自动降级为 mock，
保证主体流程仍可运行，但会明确标记"降级"，不假装云端模型正常。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from urllib.parse import urlsplit, urlunsplit
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from core.utils import truncate
from model.profiles import PROFILES, apply_profile
from model.usage import UsageUnavailable, attempt_scope, request_id

logger = logging.getLogger(__name__)


SCHEDULED_VOICE_INPUT_BYTES = 12_000
SCHEDULED_VOICE_OUTPUT_TOKENS = 256


@dataclass(slots=True)
class ModelResponse:
    text: str
    provider: str
    model: str
    latency_ms: int
    fallback: bool = False
    error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    sources: list[dict[str, str]] = field(default_factory=list)
    truncated: bool = False
    finish_reason: str | None = None
    degraded: bool = False


class ModelAdapter(ABC):
    provider = "base"
    model = "base"

    @property
    @abstractmethod
    def available(self) -> bool:
        ...

    @abstractmethod
    def generate(
        self, messages: list[dict[str, str]], context: dict[str, Any] | None = None
    ) -> ModelResponse:
        ...


class MockModelAdapter(ModelAdapter):
    """本地降级模型：不联网、不编造外部事实，只做流程性回应。"""

    provider = "mock"
    model = "mock-elysia-local"

    @property
    def available(self) -> bool:
        return True

    def generate(
        self, messages: list[dict[str, str]], context: dict[str, Any] | None = None
    ) -> ModelResponse:
        context = context or {}
        user_text = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                user_text = message.get("content", "")
                break
        trust = context.get("trust_state", "UNCERTAIN")
        is_question = bool(context.get("is_question", True))
        memories = context.get("memories", []) or []
        emotion = context.get("emotion", {}) or {}
        personality_hint = context.get("personality_hint", "温和、诚实、重视连续性")

        parts = [f"我听到你说：{truncate(user_text, 160)}"]
        if memories:
            snippets = "；".join(
                f"{truncate(item.get('summary') or item.get('content', ''), 42)}"
                f"（{item.get('source_type', 'UNKNOWN')}）"
                for item in memories[:3]
            )
            parts.append(f"我检索到与当前话题相关的记忆：{snippets}。")
        elif is_question:
            parts.append("我没有检索到直接相关的长期记忆。")
        if is_question and trust in {"UNCERTAIN", "CONFLICTED", "UNKNOWN"}:
            parts.append(
                "目前依据还不充分，我会把它标记为不确定，而不是编造一个确定答案。"
            )
        parts.append(
            f"（当前处于本地 mock 模型降级模式，未调用云端模型；"
            f"情绪基调：{emotion.get('dominant', '平静')}；人格提示：{personality_hint}）"
        )
        text = "\n".join(parts)
        return ModelResponse(
            text=text,
            provider=self.provider,
            model=self.model,
            latency_ms=1,
            fallback=True,
            error=None,
            degraded=True,
        )


class OpenAICompatibleAdapter(ModelAdapter):
    """OpenAI 兼容 Chat Completions 适配器，使用标准库 urllib。"""

    provider = "openai-compatible"
    model = "gpt-4o-mini"

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        *,
        timeout: float = 30.0,
        max_retries: int = 2,
        provider: str | None = None,
        web_tools: bool = False,
        proxy_url: str = "",
        proxy_fallback_direct: bool = True,
        usage_ledger=None,
        usage_feature: str = "chat",
        usage_channel: str = "backend",
        usage_trigger: str = "user",
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.web_tools = web_tools
        self.proxy_fallback_direct = proxy_fallback_direct
        self.usage_ledger = usage_ledger
        self.unrecorded_usage_count = 0
        self.usage_feature = usage_feature
        self.usage_channel = usage_channel
        self.usage_trigger = usage_trigger
        self._proxy_opener = (urllib.request.build_opener(urllib.request.ProxyHandler(
            {"http": proxy_url, "https": proxy_url})) if proxy_url else None)
        if provider:
            self.provider = provider

    def _open(self, request, *, timeout):
        if self._proxy_opener is None:
            return urllib.request.urlopen(request, timeout=timeout)
        try:
            return self._proxy_opener.open(request, timeout=timeout)
        except urllib.error.HTTPError:
            # 服务器已响应（401/404/5xx 等），不是通道问题，原样抛出
            raise
        except (urllib.error.URLError, OSError) as exc:
            if not self.proxy_fallback_direct or getattr(request, "_elysia_single_transport", False):
                raise
            logger.warning("模型代理通道不可用（%s），本次请求改为直连", type(exc).__name__)
            if meter := getattr(request, "_elysia_usage", None):
                meter.next_transport()
            return urllib.request.urlopen(request, timeout=timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def generate(
        self, messages: list[dict[str, str]], context: dict[str, Any] | None = None
    ) -> ModelResponse:
        if not self.available:
            raise RuntimeError("模型 API Key 未配置")
        endpoint = f"{self.base_url}/chat/completions"
        request_body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        context = context or {}
        proactive_voice = context.get("purpose") == "proactive_voice"
        scheduled_voice = proactive_voice and context.get("scheduled_proactive") is True
        structured = bool(context.get("language_json"))
        json_only = bool((context or {}).get("json_only"))
        no_web = bool((context or {}).get("no_web"))
        if structured or json_only:
            request_body.update({
                "response_format": {"type": "json_object"},
                "max_tokens": 1200,
            })
        if structured:
            request_body["thinking"] = {"type": "disabled"}
        elif not no_web and not json_only and self.web_tools and self.model == "deepseek-flash":
            # 历史筛选可能留下没有用户前文的回复，DeepSeek 联网请求会拒绝这种顺序。
            first_user = next((i for i, item in enumerate(messages) if item["role"] == "user"), len(messages))
            messages = [item for item in messages[:first_user] if item["role"] != "assistant"] + messages[first_user:]
            # DeepSeek 托管网页工具会在服务端检索/读取并返回 citations；
            # 禁用 thinking 以使用轻量搜索模式，避免把网页正文交给本地执行。
            request_body.update({
                "messages": messages,
                "thinking": {"type": "disabled"},
                "tools": [
                    {"type": "deepseek_web_search"},
                    {"type": "deepseek_read_url"},
                ],
            })
        if no_web:
            # 主动措辞等纯表达上下文不得通过供应商托管工具联网或启用思考模式。
            request_body.pop("tools", None)
            request_body.pop("thinking", None)
        if scheduled_voice:
            if sum(len(message["content"].encode("utf-8")) for message in messages) > SCHEDULED_VOICE_INPUT_BYTES:
                raise ModelCallError("主动措辞输入超过预留预算")
            request_body["max_tokens"] = SCHEDULED_VOICE_OUTPUT_TOKENS
            if self.provider == "deepseek":
                request_body["thinking"] = {"type": "disabled"}
        research = bool((context or {}).get("public_web_research"))
        if research:
            request_body["max_tokens"] = 1200
        profile_name = context.get("model_profile")
        if profile_name in PROFILES:
            apply_profile(request_body, profile_name, bool(context.get("model_profile_enabled")))
        body = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        last_error: Exception | None = None
        started = time.perf_counter()
        # 单轮可走代理和直连各一次，后台措辞不再叠加适配器重试。
        max_retries = 0 if research or proactive_voice else self.max_retries
        timeout = min(self.timeout, 4.0) if proactive_voice else self.timeout
        feature = context.get("usage_feature", "research" if research else self.usage_feature)
        trigger = context.get("usage_trigger", "background" if research else self.usage_trigger)
        channel = context.get("usage_channel", self.usage_channel)
        logical_request = context.get("usage_request_id") or request_id()
        extra = {"qq_private_image": "image", "video_analysis": "video"}.get(feature)
        if extra is None and request_body.get("tools"):
            extra = "web_tools"
        request_meta = {
            "message_count": len(messages),
            "roles": [item.get("role") for item in messages],
            "content_lengths": [len(item.get("content", "")) for item in messages],
            "total_content_chars": sum(len(item.get("content", "")) for item in messages),
            "system_sha256": hashlib.sha256(
                (messages[0].get("content", "") if messages else "").encode("utf-8")
            ).hexdigest(),
            "tools": request_body.get("tools"),
            "thinking": request_body.get("thinking"),
            "response_format": request_body.get("response_format"),
            "max_tokens": request_body.get("max_tokens"),
            "temperature": request_body.get("temperature"),
            "top_p": request_body.get("top_p"),
            "profile": profile_name,
        }
        for attempt in range(max_retries + 1):
            built_response = None
            try:
                request = urllib.request.Request(
                    endpoint, data=body, headers=headers, method="POST"
                )
                if scheduled_voice:
                    request._elysia_single_transport = True
                with attempt_scope(self.usage_ledger, logical_request, feature, trigger, channel,
                                   self.provider, self.model, extra_kind=extra) as meter:
                    request._elysia_usage = meter
                    with self._open(request, timeout=timeout) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if meter:
                        meter.capture(payload)
                    if payload.get("error"):
                        raise ModelCallError("云端模型返回错误，未生成完整回复")
                    choice = payload["choices"][0]
                    finish_reason = choice.get("finish_reason")
                    if finish_reason == "length":
                        raise ModelCallError("模型输出达到长度上限，内容不完整")
                    if structured and finish_reason != "stop":
                        raise ModelCallError("结构化分析回复未完整结束")
                    message = choice["message"]
                    text = message.get("content") or ""
                    if structured or json_only:
                        try:
                            structured_reply = json.loads(text)
                        except (ValueError, TypeError) as exc:
                            raise ModelCallError("结构化分析回复不是有效 JSON") from exc
                        if not isinstance(structured_reply, dict):
                            raise ModelCallError("结构化分析回复不是 JSON 对象")
                    sources = self._sources_from_message(message)
                    latency = int((time.perf_counter() - started) * 1000)
                    built_response = ModelResponse(
                        text=text,
                        provider=self.provider,
                        model=payload.get("model") or self.model,
                        latency_ms=latency,
                        fallback=False,
                        usage=payload.get("usage", {}),
                        sources=sources,
                        finish_reason=finish_reason,
                    )
            except UsageUnavailable:
                if built_response is None:
                    raise
                self.unrecorded_usage_count += 1
                built_response.error = "模型已回复，但用量账本记录缺失"
                logger.error("模型回复用量未能落盘 provider=%s model=%s", self.provider, self.model)
            except Exception as exc:
                last_error = exc
                if isinstance(exc, urllib.error.HTTPError):
                    error_headers = getattr(exc, "headers", None) or {}
                    content_length = error_headers.get("Content-Length")
                    response_bytes = (
                        int(content_length)
                        if isinstance(content_length, str) and content_length.isdigit()
                        else None
                    )
                    logger.warning(
                        "模型 HTTP 错误 provider=%s model=%s status=%s response_bytes=%s request=%s",
                        self.provider,
                        self.model,
                        exc.code,
                        response_bytes if response_bytes is not None else "unknown",
                        json.dumps(request_meta, ensure_ascii=False),
                    )
                if not self._retryable(exc) or attempt >= max_retries:
                    break
                time.sleep(min(2 ** attempt * 0.2, 1.0))
            if built_response is not None:
                return built_response
        latency = int((time.perf_counter() - started) * 1000)
        if isinstance(last_error, ModelCallError):
            message = str(last_error)
        elif isinstance(last_error, urllib.error.HTTPError):
            message = f"模型 HTTP 请求失败（状态 {last_error.code}）"
        else:
            message = f"模型请求失败（{type(last_error).__name__}）"
        raise ModelCallError(message, latency) from None

    @staticmethod
    def _retryable(error: Exception) -> bool:
        if isinstance(error, urllib.error.HTTPError):
            return error.code in {408, 425, 429} or error.code >= 500
        return isinstance(error, (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            OSError,
            json.JSONDecodeError,
        ))

    @staticmethod
    def _sources_from_message(message: dict[str, Any]) -> list[dict[str, str]]:
        """从 DeepSeek 的 citations / server_tool_calls 提取可展示来源。"""
        found: list[dict[str, str]] = []
        seen: set[str] = set()

        def visit(value: Any) -> None:
            if isinstance(value, dict):
                url = value.get("url")
                if isinstance(url, str) and url.startswith(("https://", "http://")):
                    if url not in seen:
                        title = value.get("title") or value.get("site_name") or url
                        found.append({"title": str(title), "url": url})
                        seen.add(url)
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        # 优先展示答案实际标注的页面；若无 annotations，才回退到检索结果。
        visit(message.get("annotations", []))
        if not found:
            visit(message.get("server_tool_calls", []))
        return found[:8]


class DeepSeekAdapter(OpenAICompatibleAdapter):
    provider = "deepseek"
    model = "deepseek-chat"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com/v1",
        model: str = "deepseek-chat",
        *,
        timeout: float = 30.0,
        max_retries: int = 2,
        web_tools: bool = True,
        proxy_url: str = "",
        proxy_fallback_direct: bool = True,
        usage_ledger=None,
        usage_feature: str = "chat",
        usage_channel: str = "backend",
        usage_trigger: str = "user",
    ) -> None:
        super().__init__(
            api_key,
            base_url,
            model,
            timeout=timeout,
            max_retries=max_retries,
            provider="deepseek",
            web_tools=web_tools,
            proxy_url=proxy_url,
            proxy_fallback_direct=proxy_fallback_direct,
            usage_ledger=usage_ledger,
            usage_feature=usage_feature,
            usage_channel=usage_channel,
            usage_trigger=usage_trigger,
        )

    def transcribe_audio(self, audio: bytes) -> str:
        """使用 DeepSeek ASR 将短视频音轨转写成文本。"""
        if not self.available:
            raise ModelCallError("模型 API Key 未配置")
        boundary = f"elysia-{uuid.uuid4().hex}"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="video-audio.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("ascii") + audio + f"\r\n--{boundary}--\r\n".encode("ascii")
        parts = urlsplit(self.base_url)
        prefix = parts.path.rstrip("/")
        if prefix.endswith("/v1"):
            prefix = prefix[:-3]
        endpoint = urlunsplit((parts.scheme, parts.netloc, prefix + "/v1/tools/asr", "", ""))
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with attempt_scope(self.usage_ledger, request_id(), "audio_transcription", "user", self.usage_channel,
                               self.provider, self.model, extra_kind="audio") as meter:
                request._elysia_usage = meter
                with self._open(request, timeout=max(self.timeout, 120.0)) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if meter:
                    meter.capture(payload)
                return str(payload.get("text") or "").strip()
        except Exception as exc:
            raise ModelCallError(f"视频语音转写失败：{exc}") from exc


class ModelCallError(RuntimeError):
    def __init__(self, message: str, latency_ms: int = 0) -> None:
        super().__init__(message)
        self.latency_ms = latency_ms


class ResponseNormalizer:
    @staticmethod
    def normalize(text: str | None) -> str:
        cleaned = (text or "").strip()
        if not cleaned:
            return "（模型返回为空。为避免编造内容，本次不生成虚假回复。）"
        return cleaned
