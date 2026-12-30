"""provider 契约（04-engine-context.md 第 2 节）。

引擎只依赖这里的 `Provider` 协议；真实实现在 `app.provider.openai`。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from app.tools.base import ToolDefinition

FinishReason = Literal["end_turn", "tool_use", "max_tokens", "stop"]
ChunkType = Literal["text_delta", "tool_call_delta", "usage", "done"]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = False


@dataclass(frozen=True)
class ProviderResponse:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = Usage()
    model: str = ""
    finish_reason: FinishReason = "end_turn"


class ProviderError(RuntimeError):
    """provider 调用失败；引擎据此决定是否终止轮次。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        recoverable: bool = False,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.recoverable = recoverable
        # 429 可能带 Retry-After，供重试层决定退避时长（F-33）
        self.retry_after_s = retry_after_s


class Provider(Protocol):
    async def complete(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout_s: int,
    ) -> ProviderResponse: ...


@dataclass(frozen=True)
class StreamChunk:
    """流式分片（04-engine-context.md 2.1 / 2.3）。

    `done` 分片带拼好的 `ProviderResponse`，与 `complete()` 的输出结构一致；
    流中途出错时抛 `ProviderError`，已发出的分片由调用方丢弃。
    """

    type: ChunkType
    text: str = ""
    tool_call_index: int = 0
    tool_call_id: str = ""
    tool_name: str = ""
    args_delta: str = ""
    usage: Usage | None = None
    response: ProviderResponse | None = None


class StreamingProvider(Protocol):
    def stream(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout_s: int,
    ) -> AsyncIterator[StreamChunk]: ...


class CompleteOnlyStream:
    """只有 `complete()` 的 provider 降级成流式：只给 `done`，不产生增量分片。"""

    def __init__(self, provider: Provider) -> None:
        self._provider = provider

    async def stream(self, **kwargs: Any) -> AsyncIterator[StreamChunk]:
        response = await self._provider.complete(**kwargs)
        yield StreamChunk(type="done", response=response)


def stream_of(provider: Provider) -> StreamingProvider:
    """引擎统一走流式；没实现 `stream()` 的 provider 用 `complete()` 兜底。"""
    return provider if hasattr(provider, "stream") else CompleteOnlyStream(provider)


def tool_specs(definitions: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
    """OpenAI 兼容的 function calling 形状（provider 在 base_url 后拼 /chat/completions）。"""
    return [
        {
            "type": "function",
            "function": {
                "name": definition.name,
                "description": definition.description,
                "parameters": definition.parameters,
            },
        }
        for definition in definitions
    ]
