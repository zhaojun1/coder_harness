"""F-34 provider 多模型路由：主模型不可用时切备用，流式不在已产出后切换。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from app.provider.base import ProviderError, ProviderResponse, StreamChunk
from app.provider.routing import RoutingProvider

pytestmark = pytest.mark.unit


class ModelAwareProvider:
    """按 model 决定成功或失败的假 provider。"""

    def __init__(self, *, fail_models: set[str], error_code: str = "PROVIDER_SERVER_ERROR"):
        self._fail_models = fail_models
        self._error_code = error_code
        self.calls: list[str] = []
        self.yield_before_fail = False

    def _check(self, model: str) -> None:
        if model in self._fail_models:
            raise ProviderError(self._error_code, "主模型不可用", recoverable=True)

    async def complete(self, *, model: str, **kwargs: Any) -> ProviderResponse:
        self.calls.append(model)
        self._check(model)
        return ProviderResponse(content=f"from {model}", model=model)

    async def stream(self, *, model: str, **kwargs: Any) -> AsyncIterator[StreamChunk]:
        self.calls.append(model)
        if model in self._fail_models:
            if self.yield_before_fail:
                yield StreamChunk(type="text_delta", text="partial")
            raise ProviderError(self._error_code, "主模型不可用", recoverable=True)
        yield StreamChunk(type="text_delta", text="ok")
        yield StreamChunk(type="done", response=ProviderResponse(content="ok", model=model))


async def test_complete_falls_back_to_fallback_model():
    inner = ModelAwareProvider(fail_models={"primary"})
    fallback_events: list[tuple[str, str, str]] = []
    router = RoutingProvider(
        inner,
        fallback_model="backup",
        on_fallback=lambda a, b, c: fallback_events.append((a, b, c)),
    )

    response = await router.complete(
        messages=[], tools=[], model="primary", temperature=0.0, max_tokens=100, timeout_s=5
    )

    assert response.model == "backup"
    assert inner.calls == ["primary", "backup"]
    assert fallback_events == [("primary", "backup", "PROVIDER_SERVER_ERROR")]


async def test_stream_falls_back_before_any_chunk():
    inner = ModelAwareProvider(fail_models={"primary"})
    router = RoutingProvider(inner, fallback_model="backup")

    chunks = [
        chunk
        async for chunk in router.stream(
            messages=[], tools=[], model="primary", temperature=0.0, max_tokens=100, timeout_s=5
        )
    ]

    assert inner.calls == ["primary", "backup"]
    assert [chunk.text for chunk in chunks if chunk.type == "text_delta"] == ["ok"]
    assert chunks[-1].response is not None
    assert chunks[-1].response.model == "backup"


async def test_stream_does_not_fallback_after_text_emitted():
    inner = ModelAwareProvider(fail_models={"primary"})
    inner.yield_before_fail = True
    router = RoutingProvider(inner, fallback_model="backup")

    received: list[StreamChunk] = []
    with pytest.raises(ProviderError):
        async for chunk in router.stream(
            messages=[], tools=[], model="primary", temperature=0.0, max_tokens=100, timeout_s=5
        ):
            received.append(chunk)

    assert inner.calls == ["primary"]
    assert received and received[0].text == "partial"


async def test_no_fallback_without_fallback_model_or_for_non_transient_errors():
    inner = ModelAwareProvider(fail_models={"primary"})
    router = RoutingProvider(inner, fallback_model="")
    with pytest.raises(ProviderError):
        await router.complete(
            messages=[], tools=[], model="primary", temperature=0.0, max_tokens=10, timeout_s=1
        )
    assert inner.calls == ["primary"]

    auth_inner = ModelAwareProvider(fail_models={"primary"}, error_code="AUTH_FAILED")
    router = RoutingProvider(auth_inner, fallback_model="backup")
    with pytest.raises(ProviderError):
        await router.complete(
            messages=[], tools=[], model="primary", temperature=0.0, max_tokens=10, timeout_s=1
        )
    assert auth_inner.calls == ["primary"]
