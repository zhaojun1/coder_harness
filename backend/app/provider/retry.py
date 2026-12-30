"""provider 超时 / 重试 / 限流退避（F-33）。

策略见 `docs/04-engine-context.md` 2.2：
网络瞬断 / 5xx 最多重试 `max_retries` 次（默认 3），429 最多重试 5 次；
指数退避 + 抖动；429 优先按 `Retry-After` 退避。其余错误不重试。
流式只在尚未产出任何分片时重试 —— 已产出的分片不能收回，重放会重复。
"""

from __future__ import annotations

import asyncio
import logging
import random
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

NETWORK_MAX_RETRIES = 3
SERVER_MAX_RETRIES = 3
RATE_LIMIT_MAX_RETRIES = 5
BASE_DELAY_S = 1.0
JITTER_RATIO = 0.25


def retry_limit_for(error: ProviderError, max_retries: int) -> int:
    """返回该错误允许的最大重试次数；0 表示不重试。"""
    if error.code in ("PROVIDER_TIMEOUT", "PROVIDER_UNREACHABLE"):
        return max_retries
    if error.code == "PROVIDER_SERVER_ERROR":
        return min(SERVER_MAX_RETRIES, max_retries) if max_retries else 0
    if error.code == "RATE_LIMITED":
        return RATE_LIMIT_MAX_RETRIES
    return 0


def backoff_delay(
    attempt: int,
    *,
    retry_after_s: float | None,
    rand: Callable[[], float],
) -> float:
    """第 `attempt` 次重试（从 0 开始）前的等待秒数。"""
    if retry_after_s is not None:
        return max(0.0, retry_after_s)
    base = BASE_DELAY_S * (2**attempt)
    return base + base * JITTER_RATIO * rand()


class RetryingProvider:
    """给任意 provider 套上重试与退避；引擎与路由只依赖原 `Provider` 协议。"""

    def __init__(
        self,
        provider: Provider,
        *,
        max_retries: int = NETWORK_MAX_RETRIES,
        sleep: Callable[[float], Any] | None = None,
        rand: Callable[[], float] | None = None,
    ) -> None:
        self._provider = provider
        self._stream = stream_of(provider)
        self._max_retries = max(0, int(max_retries))
        self._sleep = sleep or asyncio.sleep
        self._rand = rand or random.random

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
        attempt = 0
        while True:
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
                limit = retry_limit_for(exc, self._max_retries)
                if attempt >= limit:
                    raise
                delay = backoff_delay(
                    attempt, retry_after_s=exc.retry_after_s, rand=self._rand
                )
                self._log_retry(exc, attempt, delay)
                attempt += 1
                await self._sleep(delay)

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
        attempt = 0
        while True:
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
                # 已经产出过分片就不能重放；否则引擎会收到重复文本
                if yielded:
                    raise
                limit = retry_limit_for(exc, self._max_retries)
                if attempt >= limit:
                    raise
                delay = backoff_delay(
                    attempt, retry_after_s=exc.retry_after_s, rand=self._rand
                )
                self._log_retry(exc, attempt, delay)
                attempt += 1
                await self._sleep(delay)

    def _log_retry(self, exc: ProviderError, attempt: int, delay: float) -> None:
        log(
            logger,
            "模型请求重试",
            level=logging.WARNING,
            error_code=exc.code,
            attempt=attempt + 1,
            delay_s=round(delay, 3),
        )
