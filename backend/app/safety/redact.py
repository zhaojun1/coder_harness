"""敏感信息脱敏（F-20，docs/security.md 8.2）。

在送模型前与写日志前执行；规则不放宽：银行卡号必须过 Luhn 校验避免误伤时间戳 / 哈希。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")
_API_KEYS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_PASSWORD = re.compile(
    r"(?i)\b(password|passwd|secret)\s*([=:])\s*"
    r"(\"[^\"]*\"|'[^']*'|[^\s;,\"']+)"
)
_ID_CARD = re.compile(
    r"(?<![0-9A-Za-z])[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])"
)
_DIGITS_16_19 = re.compile(r"(?<!\d)\d{16,19}(?!\d)")


@dataclass(frozen=True)
class RedactionResult:
    text: str
    counts: dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def _luhn_ok(digits: str) -> bool:
    total = 0
    parity = len(digits) % 2
    for index, char in enumerate(digits):
        value = int(char)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def redact_text(text: str) -> RedactionResult:
    if not text:
        return RedactionResult(text, {})
    counts: dict[str, int] = {}

    def bump(kind: str) -> None:
        counts[kind] = counts.get(kind, 0) + 1

    def replace_private(match: re.Match[str]) -> str:
        bump("private_key")
        return "[REDACTED:private_key]"

    def replace_jwt(match: re.Match[str]) -> str:
        bump("jwt")
        return "[REDACTED:jwt]"

    def replace_api_key(match: re.Match[str]) -> str:
        bump("api_key")
        return "[REDACTED:api_key]"

    def replace_password(match: re.Match[str]) -> str:
        bump("secret")
        return f"{match.group(1)}{match.group(2)}[REDACTED:secret]"

    def replace_id_card(match: re.Match[str]) -> str:
        bump("id_card")
        return "[REDACTED:id_card]"

    def replace_bank_card(match: re.Match[str]) -> str:
        digits = match.group(0)
        if _luhn_ok(digits):
            bump("bank_card")
            return "[REDACTED:bank_card]"
        return digits

    result = _PRIVATE_KEY.sub(replace_private, text)
    result = _JWT.sub(replace_jwt, result)
    for pattern in _API_KEYS:
        result = pattern.sub(replace_api_key, result)
    result = _PASSWORD.sub(replace_password, result)
    result = _ID_CARD.sub(replace_id_card, result)
    result = _DIGITS_16_19.sub(replace_bank_card, result)
    return RedactionResult(result, counts)


def redact_messages(
    messages: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """复制消息并脱敏文本内容；返回 (新消息, redacted_count)。"""
    total = 0
    cleaned: list[dict[str, Any]] = []
    for message in messages:
        item = dict(message)
        content = item.get("content")
        if isinstance(content, str):
            result = redact_text(content)
            item["content"] = result.text
            total += result.total
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    result = redact_text(part["text"])
                    total += result.total
                    parts.append({**part, "text": result.text})
                else:
                    parts.append(part)
            item["content"] = parts
        tool_calls = item.get("tool_calls")
        if isinstance(tool_calls, list):
            cleaned_calls = []
            for call in tool_calls:
                if isinstance(call, dict) and isinstance(call.get("function"), dict):
                    function = call["function"]
                    arguments = function.get("arguments")
                    if isinstance(arguments, str):
                        result = redact_text(arguments)
                        total += result.total
                        call = {
                            **call,
                            "function": {**function, "arguments": result.text},
                        }
                cleaned_calls.append(call)
            item["tool_calls"] = cleaned_calls
        cleaned.append(item)
    return cleaned, total
