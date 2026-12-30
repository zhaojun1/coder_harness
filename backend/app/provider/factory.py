"""按配置构造 provider。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.config import AppConfig
from app.provider.base import Provider, ProviderError, ProviderResponse
from app.provider.fake import ScriptedProvider, demo_script
from app.provider.openai import OpenAIProvider
from app.provider.retry import RetryingProvider
from app.provider.routing import RoutingProvider


class UnimplementedProvider:
    """未知 `provider.kind` 的兜底：让轮次以明确错误失败，而不是假装成功。"""

    def __init__(self, kind: str) -> None:
        self._kind = kind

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
        raise ProviderError(
            "PROVIDER_UNAVAILABLE",
            f"未知的 provider.kind：{self._kind}（可选 openai / fake）",
            recoverable=False,
        )


def build_provider(config: AppConfig, *, api_key: str | None = None) -> Provider:
    kind = config.provider.kind
    if kind == "fake":
        return ScriptedProvider(demo_script())
    if kind == "openai":
        if api_key is not None and api_key != config.provider.api_key:
            config = config.model_copy(
                update={
                    "provider": config.provider.model_copy(
                        update={"api_key": api_key}
                    )
                }
            )
        inner: Provider = RetryingProvider(
            OpenAIProvider(config), max_retries=config.provider.max_retries
        )
        if config.provider.fallback_model.strip():
            return RoutingProvider(
                inner,
                fallback_model=config.provider.fallback_model,
                primary_model=config.provider.model,
            )
        return inner
    return UnimplementedProvider(kind)
