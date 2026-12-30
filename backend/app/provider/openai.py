"""真实 provider（F-60 / F-32）：OpenAI 兼容的 `/chat/completions`，非流式与流式。

M0 只做错误分类，不做重试与退避（F-33）。可恢复性写进 `ProviderError.recoverable`，
由引擎决定如何收尾。响应体与密钥都不进错误信息与日志。
"""

from __future__ import annotations

import email.utils
import json
import logging
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx

from app.config import AppConfig
from app.observability.logging import get_logger, log
from app.provider.base import (
    FinishReason,
    ProviderError,
    ProviderResponse,
    StreamChunk,
    ToolCall,
    Usage,
)

logger = get_logger("provider")

_FINISH_REASONS: dict[str, FinishReason] = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "length": "max_tokens",
}


def _estimate_tokens(text: str) -> int:
    """usage 缺失时的粗估：只用于预算闸门，不用于计价。"""
    return max(1, len(text) // 4)


def _cache_hit_ratio(cached: int, input_tokens: int) -> float:
    if input_tokens <= 0:
        return 0.0
    return round(cached / input_tokens, 3)


# 只用来分类"上下文超长"类 400，不把响应体带进错误信息（可能回显请求内容）
_CONTEXT_LENGTH_MARKERS = (
    "context_length_exceeded",
    "context length",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "input length",
)


def _retry_after_seconds(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    return max(0.0, parsed.timestamp() - time.time())


def _http_error(
    status: int,
    *,
    headers: Any = None,
    body_text: str = "",
) -> ProviderError:
    # 只带状态码：响应体可能回显请求内容，不进错误信息
    if status in (401, 403):
        return ProviderError(
            "AUTH_FAILED", f"模型鉴权失败（HTTP {status}）", recoverable=False
        )
    if status == 429:
        retry_after = None
        if headers is not None:
            retry_after = _retry_after_seconds(headers.get("retry-after"))
        return ProviderError(
            "RATE_LIMITED",
            "模型限流（HTTP 429）",
            recoverable=True,
            retry_after_s=retry_after,
        )
    if status >= 500:
        return ProviderError(
            "PROVIDER_SERVER_ERROR", f"模型服务端错误（HTTP {status}）", recoverable=True
        )
    if status == 400 and any(
        marker in body_text.lower() for marker in _CONTEXT_LENGTH_MARKERS
    ):
        return ProviderError(
            "CONTEXT_LENGTH_EXCEEDED",
            "模型上下文超长（HTTP 400）",
            recoverable=False,
        )
    return ProviderError(
        "PROVIDER_BAD_REQUEST", f"模型请求被拒绝（HTTP {status}）", recoverable=False
    )


class OpenAIProvider:
    def __init__(
        self,
        config: AppConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = config.provider.base_url.rstrip("/")
        self._api_key = config.provider.api_key
        self._transport = transport

    async def complete(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout_s: int,
    ) -> ProviderResponse:
        if not self._base_url or not model:
            raise ProviderError(
                "PROVIDER_MISCONFIGURED",
                "provider.base_url 或 provider.model 未配置",
                recoverable=False,
            )

        payload: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = list(tools)
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=timeout_s, transport=self._transport
            ) as client:
                response = await client.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "PROVIDER_TIMEOUT",
                f"模型请求超时（{timeout_s}s）",
                recoverable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                "PROVIDER_UNREACHABLE",
                f"模型接口不可达：{type(exc).__name__}",
                recoverable=True,
            ) from exc
        duration_ms = int((time.monotonic() - started) * 1000)

        if response.status_code >= 400:
            body_text = response.text[:4096] if response.status_code == 400 else ""
            error = _http_error(
                response.status_code, headers=response.headers, body_text=body_text
            )
            log(
                logger,
                "模型请求失败",
                level=logging.WARNING,
                error_code=error.code,
                status_code=response.status_code,
                duration_ms=duration_ms,
            )
            raise error

        try:
            body = response.json()
            choice = body["choices"][0]
            message = choice["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError(
                "PROVIDER_BAD_RESPONSE",
                "模型响应缺少 choices[0].message",
                recoverable=False,
            ) from exc
        if not isinstance(message, dict) or not isinstance(choice, dict):
            raise ProviderError(
                "PROVIDER_BAD_RESPONSE",
                "模型响应的 choice.message 不是对象",
                recoverable=False,
            )

        content = message.get("content") or ""
        tool_calls = tuple(_parse_tool_calls(message.get("tool_calls") or []))
        usage = _parse_usage(body.get("usage"), messages, content)
        raw_reason = str(choice.get("finish_reason") or "")
        finish_reason = _FINISH_REASONS.get(raw_reason, "stop")
        if tool_calls:
            finish_reason = "tool_use"

        log(
            logger,
            "模型请求完成",
            model=str(body.get("model") or model),
            duration_ms=duration_ms,
            input_tokens=usage.input_tokens,
            cached_tokens=usage.cached_tokens,
            cache_hit_ratio=_cache_hit_ratio(
                usage.cached_tokens, usage.input_tokens
            ),
            output_tokens=usage.output_tokens,
        )
        return ProviderResponse(
            content=content,
            tool_calls=tool_calls,
            usage=usage,
            model=str(body.get("model") or model),
            finish_reason=finish_reason,
        )

    async def stream(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout_s: int,
    ) -> AsyncIterator[StreamChunk]:
        """SSE 流式（F-32）：分片按序产出，末片 `done` 带拼好的 `ProviderResponse`。

        同一 `tool_call` 的分片按 `index` 归属，不与别的调用交错；流中途出错抛
        `ProviderError`，已产出的分片由调用方丢弃（04-engine-context.md 2.3）。
        `delta.reasoning`（思考过程）不进分片也不进最终回复，与非流式保持一致。
        """
        if not self._base_url or not model:
            raise ProviderError(
                "PROVIDER_MISCONFIGURED",
                "provider.base_url 或 provider.model 未配置",
                recoverable=False,
            )

        payload: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            # 末帧带 usage；服务端不支持时该帧缺席，usage 退回估算
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = list(tools)
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        usage: Usage | None = None
        raw_reason = ""
        model_name = model
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=timeout_s, transport=self._transport
            ) as client:
                async with client.stream(
                    "POST",
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                ) as response:
                    if response.status_code >= 400:
                        raw_body = await response.aread()
                        body_text = (
                            raw_body[:4096].decode("utf-8", "ignore")
                            if response.status_code == 400
                            else ""
                        )
                        raise _http_error(
                            response.status_code,
                            headers=response.headers,
                            body_text=body_text,
                        )
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data:
                            continue
                        if data == "[DONE]":
                            break
                        try:
                            body = json.loads(data)
                        except ValueError as exc:
                            raise ProviderError(
                                "PROVIDER_BAD_RESPONSE",
                                "模型流分片不是合法 JSON",
                                recoverable=False,
                            ) from exc
                        if not isinstance(body, dict):
                            raise ProviderError(
                                "PROVIDER_BAD_RESPONSE",
                                "模型流分片不是对象",
                                recoverable=False,
                            )
                        model_name = str(body.get("model") or model_name)
                        if isinstance(body.get("usage"), dict):
                            usage = _parse_usage(body["usage"], messages, "")
                            yield StreamChunk(type="usage", usage=usage)
                        for choice in body.get("choices") or []:
                            if not isinstance(choice, dict):
                                continue
                            delta = choice.get("delta")
                            if not isinstance(delta, dict):
                                delta = {}
                            text = delta.get("content") or ""
                            if text:
                                parts.append(text)
                                yield StreamChunk(type="text_delta", text=text)
                            for item in delta.get("tool_calls") or []:
                                if not isinstance(item, dict):
                                    continue
                                index = int(item.get("index") or 0)
                                slot = calls.setdefault(
                                    index, {"id": "", "name": "", "arguments": ""}
                                )
                                if item.get("id"):
                                    slot["id"] = str(item["id"])
                                function = item.get("function")
                                if not isinstance(function, dict):
                                    function = {}
                                if function.get("name"):
                                    slot["name"] = str(function["name"])
                                args_delta = str(function.get("arguments") or "")
                                if args_delta:
                                    slot["arguments"] += args_delta
                                yield StreamChunk(
                                    type="tool_call_delta",
                                    tool_call_index=index,
                                    tool_call_id=slot["id"],
                                    tool_name=slot["name"],
                                    args_delta=args_delta,
                                )
                            if choice.get("finish_reason"):
                                raw_reason = str(choice["finish_reason"])
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "PROVIDER_TIMEOUT",
                f"模型请求超时（{timeout_s}s）",
                recoverable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                "PROVIDER_UNREACHABLE",
                f"模型接口不可达：{type(exc).__name__}",
                recoverable=True,
            ) from exc

        content = "".join(parts)
        tool_calls = tuple(
            _parse_tool_calls(
                [
                    {
                        "id": slot["id"] or f"call-{index}",
                        "function": {
                            "name": slot["name"],
                            "arguments": slot["arguments"] or None,
                        },
                    }
                    for index, slot in sorted(calls.items())
                ]
            )
        )
        finish_reason = _FINISH_REASONS.get(raw_reason, "stop")
        if tool_calls:
            finish_reason = "tool_use"
        final_usage = usage or _parse_usage(None, messages, content)
        log(
            logger,
            "模型流式请求完成",
            model=model_name,
            duration_ms=int((time.monotonic() - started) * 1000),
            input_tokens=final_usage.input_tokens,
            cached_tokens=final_usage.cached_tokens,
            cache_hit_ratio=_cache_hit_ratio(
                final_usage.cached_tokens, final_usage.input_tokens
            ),
            output_tokens=final_usage.output_tokens,
        )
        yield StreamChunk(
            type="done",
            response=ProviderResponse(
                content=content,
                tool_calls=tool_calls,
                usage=final_usage,
                model=model_name,
                finish_reason=finish_reason,
            ),
        )


def _parse_tool_calls(raw: Sequence[Any]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for index, item in enumerate(raw):
        function = item.get("function") if isinstance(item, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if not name:
            raise ProviderError(
                "PROVIDER_BAD_RESPONSE",
                "模型工具调用缺少 function.name",
                recoverable=False,
            )
        raw_args = function.get("arguments")
        if raw_args is None:
            args: dict[str, Any] = {}
        else:
            try:
                parsed = (
                    json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                )
            except (ValueError, TypeError) as exc:
                raise ProviderError(
                    "PROVIDER_BAD_RESPONSE",
                    f"模型工具调用 {name} 的参数不是合法 JSON",
                    recoverable=False,
                ) from exc
            if not isinstance(parsed, dict):
                raise ProviderError(
                    "PROVIDER_BAD_RESPONSE",
                    f"模型工具调用 {name} 的参数不是对象",
                    recoverable=False,
                )
            args = parsed
        calls.append(
            ToolCall(
                id=str(item.get("id") or f"call-{index}"),
                name=str(name),
                args=args,
            )
        )
    return calls


def _parse_usage(
    raw: Any, messages: Sequence[dict[str, Any]], content: str
) -> Usage:
    if not isinstance(raw, dict):
        return Usage(
            input_tokens=_estimate_tokens(
                json.dumps(list(messages), ensure_ascii=False)
            ),
            output_tokens=_estimate_tokens(content),
            estimated=True,
        )
    details = raw.get("prompt_tokens_details")
    try:
        return Usage(
            input_tokens=int(raw.get("prompt_tokens") or 0),
            output_tokens=int(raw.get("completion_tokens") or 0),
            cached_tokens=int(
                (details.get("cached_tokens") if isinstance(details, dict) else 0) or 0
            ),
        )
    except (TypeError, ValueError) as exc:
        raise ProviderError(
            "PROVIDER_BAD_RESPONSE", "模型 usage 字段不是整数", recoverable=False
        ) from exc
