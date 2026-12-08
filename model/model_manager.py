"""模型管理与路由（说明书 31 节）。

支持模型切换、健康状态、超时/重试后的降级，以及模型来源记录。
主体状态与模型服务分离：更换模型不会改变人格、记忆或身份。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from config.settings import Settings
from core.utils import now_iso
from model.difficulty import TaskFeatures, classify_task
from model.usage import UsageUnavailable, ledger_for_data, request_id
from model.model_adapter import (
    DeepSeekAdapter,
    MockModelAdapter,
    ModelAdapter,
    ModelCallError,
    ModelResponse,
    ResponseNormalizer,
)


BREAKER_COOLDOWN_SECONDS = 45.0


@dataclass
class ModelHealth:
    provider: str
    success: int = 0
    failure: int = 0
    consecutive_failures: int = 0
    last_success_at: str | None = None
    last_failure_at: str | None = None
    last_error: str | None = None
    opened_at: float | None = None
    _half_open_probe: bool = False
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    @property
    def healthy(self) -> bool:
        with self._lock:
            return self.consecutive_failures < 3

    def allow_request(self) -> bool:
        """熔断期间，每过一个冷却窗口只放行一次试探请求。"""
        with self._lock:
            if self.healthy:
                return True
            now = time.monotonic()
            if (
                self.opened_at is not None
                and now - self.opened_at >= BREAKER_COOLDOWN_SECONDS
                and not self._half_open_probe
            ):
                self._previous_opened_at = self.opened_at
                self.opened_at = now
                self._half_open_probe = True
                return True
            return False

    def cancel_probe(self) -> None:
        """A failed local admission did not test the upstream provider."""
        with self._lock:
            if self._half_open_probe and hasattr(self, "_previous_opened_at"):
                self.opened_at = self._previous_opened_at
            self._half_open_probe = False

    def record_success(self) -> None:
        with self._lock:
            self.success += 1
            self.consecutive_failures = 0
            self.opened_at = None
            self._half_open_probe = False
            self.last_success_at = now_iso()

    def record_failure(self, error: str) -> None:
        with self._lock:
            self.failure += 1
            self.consecutive_failures += 1
            if self.consecutive_failures >= 3:
                self.opened_at = time.monotonic()
                self._half_open_probe = False
            self.last_failure_at = now_iso()
            self.last_error = error

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "provider": self.provider,
                "success": self.success,
                "failure": self.failure,
                "consecutive_failures": self.consecutive_failures,
                "healthy": self.consecutive_failures < 3,
                "last_success_at": self.last_success_at,
                "last_failure_at": self.last_failure_at,
                "last_error": self.last_error,
            }


@dataclass
class ModelRouter:
    adapters: list[ModelAdapter]
    health: dict[str, ModelHealth] = field(default_factory=dict)
    allow_mock: bool = True

    def __post_init__(self) -> None:
        for adapter in self.adapters:
            self.health.setdefault(adapter.provider, ModelHealth(adapter.provider))

    def primary(self, *, probe: bool = True, allow_mock: bool | None = None) -> ModelAdapter:
        if allow_mock is None:
            allow_mock = self.allow_mock
        for adapter in self.adapters:
            if isinstance(adapter, MockModelAdapter) and not allow_mock:
                continue
            state = self.health[adapter.provider]
            if adapter.available and (
                state.allow_request() if probe else state.healthy
            ):
                return adapter
        if not allow_mock:
            raise ModelCallError("无可用真实模型，当前调用禁止 Mock 降级")
        raise ModelCallError("无可用模型，请检查配置或等待模型服务恢复")

    def mock(self) -> ModelAdapter | None:
        for adapter in self.adapters:
            if isinstance(adapter, MockModelAdapter):
                return adapter
        return None

    def mark_success(self, provider: str) -> None:
        self.health.setdefault(provider, ModelHealth(provider)).record_success()

    def mark_failure(self, provider: str, error: str) -> None:
        self.health.setdefault(provider, ModelHealth(provider)).record_failure(error)


class ModelManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.usage = ledger_for_data(settings.data_dir)
        self.usage.close_pending()
        adapters: list[ModelAdapter] = []
        if settings.model_provider.lower() == "deepseek" and not settings.offline:
            adapters.append(
                DeepSeekAdapter(
                    settings.model_api_key,
                    settings.model_base_url,
                    settings.model_name,
                    timeout=settings.model_timeout,
                    proxy_url=settings.model_proxy_url,
                    proxy_fallback_direct=settings.model_proxy_fallback_direct,
                    max_retries=settings.model_max_retries,
                    usage_ledger=self.usage,
                    web_tools=(
                        settings.web_search_enabled
                        and settings.model_name == "deepseek-flash"
                    ),
                )
            )
        adapters.append(MockModelAdapter())
        self.router = ModelRouter(adapters, allow_mock=self._mock_allowed)
        self.normalizer = ResponseNormalizer()
        self.degraded_calls = 0
        self._degraded_lock = threading.Lock()

    @property
    def _mock_allowed(self) -> bool:
        return self.settings.offline or self.settings.allow_mock_fallback

    def _status_adapter(self) -> ModelAdapter | None:
        try:
            return self.router.primary(probe=False, allow_mock=self._mock_allowed)
        except ModelCallError:
            return None

    @property
    def mock_mode(self) -> bool:
        return isinstance(self._status_adapter(), MockModelAdapter)

    def _audit_difficulty(self, messages, context):
        raw = context.get("task_features")
        if (not self.settings.difficulty_audit_enabled or not isinstance(raw, dict)
                or context.get("usage_feature") != "chat"):
            return
        features = TaskFeatures(
            text=str(raw.get("text") or next(
                (item.get("content", "") for item in reversed(messages) if item.get("role") == "user"),
                "",
            )),
            context_chars=int(raw.get("context_chars", 0)),
            context_items=int(raw.get("context_items", 0)),
            has_image=bool(raw.get("has_image")),
            has_file=bool(raw.get("has_file")),
            requires_json=bool(raw.get("requires_json")),
            requires_citation=bool(raw.get("requires_citation")),
            quoted=bool(raw.get("quoted")),
            followup=bool(raw.get("followup")),
            correction=bool(raw.get("correction")),
            identity_sensitive=bool(raw.get("identity_sensitive")),
            multi_material=bool(raw.get("multi_material")),
        )
        context["difficulty_route"] = classify_task(features).as_dict()

    def generate(
        self, messages: list[dict[str, str]], context: dict[str, Any] | None = None
    ) -> ModelResponse:
        context = self._usage_context(context)
        self._audit_difficulty(messages, context)
        proactive_voice = context.get("purpose") == "proactive_voice"
        try:
            adapter = self.router.primary(allow_mock=self._mock_allowed and not proactive_voice)
        except ModelCallError as exc:
            if proactive_voice:
                raise ModelCallError("主动措辞的真实模型不可用") from exc
            raise
        try:
            response = adapter.generate(messages, context)
            if isinstance(adapter, MockModelAdapter):
                self._record_local(response, context)
            self.router.mark_success(adapter.provider)
            response.text = self.normalizer.normalize(response.text)
            return response
        except UsageUnavailable as exc:
            self.router.health[adapter.provider].cancel_probe()
            if context.get("usage_trigger") != "user":
                raise ModelCallError(f"模型用量账本不可用，后台任务已暂停：{exc}") from exc
            if not self._mock_allowed or proactive_voice:
                raise ModelCallError(str(exc)) from exc
            mock = self.router.mock()
            if mock is None:
                raise ModelCallError(str(exc)) from exc
            fallback = mock.generate(messages, context)
            fallback.text = self.normalizer.normalize(fallback.text)
            fallback.error = str(exc)
            self._record_local(fallback, context)
            return fallback
        except Exception as exc:
            self.router.mark_failure(adapter.provider, str(exc))
            if self._mock_allowed and not proactive_voice:
                mock = self.router.mock()
                if mock is not None:
                    fallback = mock.generate(messages, context)
                    fallback.text = self.normalizer.normalize(fallback.text)
                    fallback.error = f"{adapter.provider} 调用失败，已降级：{exc}"
                    self._record_local(fallback, context)
                    return fallback
            raise ModelCallError(str(exc)) from exc

    def generate_strict(
        self, messages: list[dict[str, str]], context: dict[str, Any] | None = None
    ) -> ModelResponse:
        try:
            adapter = self.router.primary(allow_mock=False)
        except ModelCallError as exc:
            raise ModelCallError("真实模型不可用，禁止使用 Mock 生成自我更新补丁") from exc
        try:
            response = adapter.generate(messages, self._usage_context(context, feature="self_update_generation"))
            if response.fallback or isinstance(adapter, MockModelAdapter):
                raise ModelCallError("模型调用发生降级，禁止生成自我更新补丁")
            self.router.mark_success(adapter.provider)
            response.text = self.normalizer.normalize(response.text)
            return response
        except UsageUnavailable as exc:
            self.router.health[adapter.provider].cancel_probe()
            raise ModelCallError(str(exc)) from exc
        except Exception as exc:
            self.router.mark_failure(adapter.provider, str(exc))
            raise ModelCallError(str(exc)) from exc

    def _usage_context(self, context, *, feature="chat"):
        result = dict(context or {})
        purpose = result.get("purpose")
        if result.get("public_web_research"):
            feature = "research"
        elif purpose in {"learning", "qq_group_learning_extraction", "proactive_voice"}:
            feature = purpose
        result.setdefault("usage_feature", feature)
        trigger = {"chat": "user", "proactive_voice": "proactive"}.get(feature, "background")
        result.setdefault("usage_trigger", trigger)
        result.setdefault("usage_channel", "backend")
        result.setdefault("usage_request_id", request_id())
        profile = result.get("profile") or result.get("model_profile")
        if profile is None:
            if purpose in {"translation", "proofreading"}:
                profile = purpose
            elif feature == "chat":
                profile = "chat"
        if profile in {"chat", "translation", "proofreading", "file_qa", "ocr"}:
            result["model_profile"] = profile
            result.setdefault("model_profile_enabled",
                              getattr(self.settings, f"profile_{profile}_enabled", False))
        return result

    def _record_local(self, response, context):
        response.fallback = True
        response.degraded = True
        with self._degraded_lock:
            self.degraded_calls += 1
        try:
            self.usage.local(context["usage_request_id"], context["usage_feature"], context["usage_trigger"],
                             context["usage_channel"], response.provider, response.model)
        except UsageUnavailable as exc:
            if not response.error or str(exc) not in response.error:
                response.error = f"{response.error} {exc}" if response.error else str(exc)

    def health(self) -> dict[str, Any]:
        return {name: state.as_dict() for name, state in self.router.health.items()}

    def status(self) -> dict[str, Any]:
        primary = self._status_adapter()
        mock_mode = isinstance(primary, MockModelAdapter)
        return {
            "provider": primary.provider if primary else self.settings.model_provider,
            "model": primary.model if primary else self.settings.model_name,
            "model_available": primary is not None,
            "mock_mode": mock_mode,
            "offline": self.settings.offline,
            "allow_mock_fallback": self.settings.allow_mock_fallback,
            "degraded_calls": self.degraded_calls,
            "configured": bool(self.settings.model_api_key),
            "base_url": self.settings.model_base_url,
            "web_search_enabled": (
                self.settings.web_search_enabled
                and primary is not None and not mock_mode
                and not self.settings.offline
                and self.settings.model_provider.lower() == "deepseek"
                and self.settings.model_name == "deepseek-flash"
            ),
            "difficulty_audit_enabled": self.settings.difficulty_audit_enabled,
            "unrecorded_usage_count": sum(
                getattr(adapter, "unrecorded_usage_count", 0) for adapter in self.router.adapters
            ),
            "health": self.health(),
        }
