"""F-33 provider 超时 / 重试 / 限流退避（httpx MockTransport，不联网）。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.config import load_config
from app.provider.base import ProviderError, ProviderResponse
from app.provider.factory import build_provider
from app.provider.openai import OpenAIProvider
from app.provider.retry import RetryingProvider, backoff_delay

pytestmark = pytest.mark.unit


class _Recorder:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)


def _provider(handler) -> OpenAIProvider:
    config = load_config(
        environ={
            "WCA_PROVIDER_BASE_URL": "http://model.test/v1",
            "WCA_PROVIDER_MODEL": "m",
        },
        secret_file=None,
    )
    return OpenAIProvider(config, transport=httpx.MockTransport(handler))


def _wrapped(handler, *, max_retries: int = 3):
    recorder = _Recorder()
    provider = RetryingProvider(
        _provider(handler),
        max_retries=max_retries,
        sleep=recorder.sleep,
        rand=lambda: 0.0,
    )
    return provider, recorder


async def _complete(provider):
    return await provider.complete(
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        model="m",
        temperature=0.0,
        max_tokens=64,
        timeout_s=5,
    )


async def _stream(provider):
    return [
        chunk
        async for chunk in provider.stream(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            temperature=0.0,
            max_tokens=64,
            timeout_s=5,
        )
    ]


def _ok_response() -> httpx.Response:
    return httpx.Response(
        200, json={"model": "m", "choices": [{"message": {"content": "ok"}}]}
    )


def _sse_ok() -> httpx.Response:
    body = (
        "data: "
        + json.dumps({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
        + "\n\ndata: [DONE]\n\n"
    )
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def test_factory_wraps_openai_with_retrying_provider():
    config = load_config(
        environ={"WCA_PROVIDER_BASE_URL": "http://model.test/v1"}, secret_file=None
    )
    provider = build_provider(config)
    assert isinstance(provider, RetryingProvider)


async def test_timeout_is_retried_with_exponential_backoff_then_recovers():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ReadTimeout("slow", request=request)
        return _ok_response()

    provider, recorder = _wrapped(handler)
    response = await _complete(provider)

    assert response.content == "ok"
    assert calls == 3
    assert recorder.sleeps == [1.0, 2.0]


async def test_server_error_stops_after_max_retries():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"error": "boom"})

    provider, recorder = _wrapped(handler)
    with pytest.raises(ProviderError) as exc:
        await _complete(provider)

    assert exc.value.code == "PROVIDER_SERVER_ERROR"
    # 1 次初始请求 + 3 次重试
    assert calls == 4
    assert recorder.sleeps == [1.0, 2.0, 4.0]


async def test_rate_limit_uses_retry_after_header():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429, headers={"Retry-After": "7"}, json={"error": "rate"}
            )
        return _ok_response()

    provider, recorder = _wrapped(handler)
    response = await _complete(provider)

    assert response.content == "ok"
    assert calls == 2
    assert recorder.sleeps == [7.0]


async def test_rate_limit_without_header_retries_five_times():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"error": "rate"})

    provider, recorder = _wrapped(handler)
    with pytest.raises(ProviderError) as exc:
        await _complete(provider)

    assert exc.value.code == "RATE_LIMITED"
    assert calls == 6
    assert recorder.sleeps == [1.0, 2.0, 4.0, 8.0, 16.0]


async def test_non_retryable_errors_are_not_retried():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"error": "no"})

    provider, recorder = _wrapped(handler)
    with pytest.raises(ProviderError) as exc:
        await _complete(provider)

    assert exc.value.code == "AUTH_FAILED"
    assert calls == 1
    assert recorder.sleeps == []


async def test_context_length_error_is_classified_and_not_retried():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400, json={"error": {"message": "maximum context length exceeded"}}
        )

    provider, recorder = _wrapped(handler)
    with pytest.raises(ProviderError) as exc:
        await _complete(provider)

    assert exc.value.code == "CONTEXT_LENGTH_EXCEEDED"
    assert calls == 1
    assert recorder.sleeps == []


async def test_stream_retries_before_first_chunk():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(502, json={"error": "bad gateway"})
        return _sse_ok()

    provider, recorder = _wrapped(handler)
    chunks = await _stream(provider)

    assert [chunk.type for chunk in chunks] == ["text_delta", "done"]
    assert calls == 2
    assert recorder.sleeps == [1.0]


async def test_stream_does_not_retry_after_chunks_were_yielded():
    calls = 0

    class MidFailProvider:
        async def complete(self, **kwargs) -> ProviderResponse:
            raise AssertionError("应走 stream")

        async def stream(self, **kwargs):
            from app.provider.base import StreamChunk

            nonlocal calls
            calls += 1
            yield StreamChunk(type="text_delta", text="半截")
            if calls == 1:
                raise ProviderError("PROVIDER_UNREACHABLE", "断了", recoverable=True)
            yield StreamChunk(type="done", response=ProviderResponse(content="ok"))

    recorder = _Recorder()
    provider = RetryingProvider(
        MidFailProvider(), sleep=recorder.sleep, rand=lambda: 0.0
    )
    with pytest.raises(ProviderError):
        await _stream(provider)
    assert calls == 1
    assert recorder.sleeps == []


def test_backoff_has_bounded_jitter():
    low = backoff_delay(0, retry_after_s=None, rand=lambda: 0.0)
    high = backoff_delay(0, retry_after_s=None, rand=lambda: 1.0)
    assert low == 1.0
    assert high == 1.25
    assert backoff_delay(3, retry_after_s=2.5, rand=lambda: 0.0) == 2.5
