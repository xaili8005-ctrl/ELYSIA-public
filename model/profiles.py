"""Task-specific DeepSeek request profiles with independent enable switches."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ModelProfile:
    max_tokens: int
    temperature: float | None
    response_format: str | None = None
    disable_thinking: bool = True
    frequency_penalty: float | None = None


PROFILES = {
    "chat": ModelProfile(max_tokens=512, temperature=0.7, frequency_penalty=0.2),
    "translation": ModelProfile(max_tokens=512, temperature=0.2),
    "proofreading": ModelProfile(max_tokens=512, temperature=0.1),
    "file_qa": ModelProfile(max_tokens=512, temperature=0.1, response_format="json_object"),
    "ocr": ModelProfile(max_tokens=320, temperature=None, response_format="json_object",
                       disable_thinking=False),
}


def apply_profile(body: dict, name: str, enabled: bool) -> dict:
    if not enabled:
        return body
    profile = PROFILES[name]
    body["max_tokens"] = profile.max_tokens
    body.pop("top_p", None)
    if profile.disable_thinking:
        body["thinking"] = {"type": "disabled"}
    if profile.temperature is not None:
        body["temperature"] = profile.temperature
    else:
        body.pop("temperature", None)
    if profile.response_format:
        body["response_format"] = {"type": profile.response_format}
    if profile.frequency_penalty is not None:
        body["frequency_penalty"] = profile.frequency_penalty
    return body
