"""Shared redaction for self-update model contexts."""
from __future__ import annotations

import re

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|token|secret|password|authorization)\b"
    r"\s*[:=]\s*)[\"'][^\"']{4,}[\"']"
)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(r"\b1[3-9]\d{9}\b")
_ID_CARD = re.compile(r"\b\d{17}[\dXx]\b")
_USER_PATH = re.compile(r"(?i)\b[A-Z]:\\Users\\[^\\/\s]+")
_SECRET_TOKEN = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_REPORT_PRIVATE_LINE = re.compile(
    r"(?im)^.*(?:[A-Z]:[\\/]|\\\\[^\s\\]+\\|(?<!:)//[^/\s]+/|\bfile:/|"
    r"(?<![\w:/])/(?!/)[\w.~]|对话证据\s*ID\s*[：:]|"
    r"\b(?:qq|group|member|message|user)[_-]?id\s*[:=]|(?:群号|成员号|消息\s*ID)\s*[：:]).*$"
)
_BARE_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:[A-Za-z0-9_]+_)?(?:api[_-]?key|token|secret|password)\s*[:=]\s*)"
    r"(?:[\x60][^\x60\r\n]+[\x60]|[^\s'\x22\x60;,]+)"
)


def redact_sensitive(text: str) -> str:
    text = _SECRET_ASSIGNMENT.sub(r'\1"[REDACTED]"', text)
    text = _PRIVATE_KEY.sub("[REDACTED_PRIVATE_KEY]", text)
    text = _BEARER.sub("Bearer [REDACTED]", text)
    text = _SECRET_TOKEN.sub("[REDACTED_TOKEN]", text)
    text = _EMAIL.sub("[REDACTED_EMAIL]", text)
    text = _PHONE.sub("[REDACTED_PHONE]", text)
    text = _ID_CARD.sub("[REDACTED_ID]", text)
    return _USER_PATH.sub(lambda _: r"C:\Users\[REDACTED_USER]", text)


def redact_report(text: str, secrets: tuple[str, ...]) -> str:
    """Redact machine paths, private identifiers and credentials for the HTTP response."""
    for value in sorted(set(secrets) - {""}, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    text = redact_sensitive(text)
    text = _BARE_SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", text)
    return _REPORT_PRIVATE_LINE.sub("[已隐藏敏感信息]", text)
