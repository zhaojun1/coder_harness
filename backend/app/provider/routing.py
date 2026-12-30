"""多模型路由与降级（F-34，04-engine-context.md 2.4）。

路由只发生在 provider 内部：主模型在重试耗尽后仍不可用时自动切 `provider.fallback_model`；
摘要 / 压缩请求由引擎传入 `provider.summary_model`（未配置则与主模型相同）。
流式只在尚未产出任何分片时降级，避免已发出的文本被重复追加。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from app.observability.logging import get_logger, log
from app.provider.base import (
    Provider,
    ProviderError,
    ProviderResponse,
    StreamChunk,
    stream_of,
)

logger = get_logger("provider")

# 只有"模型/服务暂时不可用"类错误才切备用；鉴权、参数、上下文超长换模型也没用
FALLBACK_ERROR_CODES = frozenset(
    {
        "PROVIDER_TIMEOUT",
        "PROVIDER_UNREACHABLE",
        "PROVIDER_SERVER_ERROR",
        "RATE_LIMITED",
    }
)


def should_fallback(error: ProviderError) -> bool:
    return error.code in FALLBACK_ERROR_CODES


class RoutingProvider:
    """同名通道内的模型路由；`ProviderResponse.model` 如实返回实际模型。"""

    def __init__(
        self,
        provider: Provider,
        *,
        fallback_model: str,
        primary_model: str = "",
        on_fallback: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self._provider = provider
        self._stream = stream_of(provider)
        self._fallback_model = fallback_model.strip()
        self._primary_model = primary_model
        self._on_fallback = on_fallback

    def _can_fallback(self, requested_model: str) -> bool:
        return bool(self._fallback_model) and requested_model != self._fallback_model

    def _record_fallback(self, requested_model: str, error: ProviderError) -> None:
        log(
            logger,
            "主模型不可用，降级到备用模型",
            level=logging.WARNING,
            model=requested_model,
            error_code=error.code,
            reason=f"{requested_model} -> {self._fallback_model}",
        )
        if self._on_fallback is not None:
            self._on_fallback(requested_model, self._fallback_model, error.code)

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
        try:
            return await self._provider.complete(
                messages=messages,
                tools=tools,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
            )
        except ProviderError as exc:
            if not should_fallback(exc) or not self._can_fallback(model):
                raise
            self._record_fallback(model, exc)
        return await self._provider.complete(
            messages=messages,
            tools=tools,
            model=self._fallback_model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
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
        yielded = False
        try:
            async for chunk in self._stream.stream(
                messages=messages,
                tools=tools,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
            ):
                yielded = True
                yield chunk
            return
        except ProviderError as exc:
            if yielded or not should_fallback(exc) or not self._can_fallback(model):
                raise
            self._record_fallback(model, exc)
        async for chunk in self._stream.stream(
            messages=messages,
            tools=tools,
            model=self._fallback_model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
        ):
            yield chunk
