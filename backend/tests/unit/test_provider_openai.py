"""F-60 真实 provider：请求形状、响应解析、错误分类（httpx MockTransport，不联网）。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.config import load_config
from app.provider.base import ProviderError
from app.provider.factory import UnimplementedProvider, build_provider
from app.provider.openai import OpenAIProvider
from app.provider.retry import RetryingProvider

pytestmark = pytest.mark.unit


def _provider(handler, *, environ=None) -> OpenAIProvider:
    config = load_config(
        environ={
            "WCA_PROVIDER_BASE_URL": "http://model.test/v1/",
            "WCA_PROVIDER_MODEL": "m",
            **(environ or {}),
        },
        secret_file=None,
    )
    return OpenAIProvider(config, transport=httpx.MockTransport(handler))


async def _complete(provider: OpenAIProvider, **overrides):
    kwargs = {
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [],
        "model": "m",
        "temperature": 0.0,
        "max_tokens": 64,
        "timeout_s": 5,
    }
    kwargs.update(overrides)
    return await provider.complete(**kwargs)


def _ok(message: dict, *, finish_reason: str = "stop", usage: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "m-real",
                "choices": [{"message": message, "finish_reason": finish_reason}],
                **({"usage": usage} if usage is not None else {}),
            },
        )

    return handler


def test_factory_picks_real_provider_for_openai_kind():
    config = load_config(
        environ={"WCA_PROVIDER_BASE_URL": "http://model.test/v1"}, secret_file=None
    )
    assert isinstance(build_provider(config), RetryingProvider)


async def test_unknown_kind_fails_turn_instead_of_pretending():
    provider = UnimplementedProvider("nope")
    with pytest.raises(ProviderError) as exc:
        await _complete(provider)
    assert exc.value.code == "PROVIDER_UNAVAILABLE"
    assert "nope" in str(exc.value)


async def test_request_shape_matches_openai_chat_completions():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"model": "m", "choices": [{"message": {"content": "ok"}}]}
        )

    await _complete(
        _provider(handler),
        tools=[{"type": "function", "function": {"name": "read_file"}}],
        temperature=0.2,
    )

    # base_url 结尾的斜杠不能拼出双斜杠
    assert seen["url"] == "http://model.test/v1/chat/completions"
    assert seen["body"]["model"] == "m"
    assert seen["body"]["temperature"] == 0.2
    assert seen["body"]["max_tokens"] == 64
    assert seen["body"]["stream"] is False
    assert seen["body"]["messages"] == [{"role": "user", "content": "hi"}]
    assert seen["body"]["tools"][0]["function"]["name"] == "read_file"
    assert "authorization" not in seen["headers"]


async def test_tools_key_omitted_when_no_tools():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"model": "m", "choices": [{"message": {"content": "ok"}}]}
        )

    await _complete(_provider(handler))
    assert "tools" not in seen["body"]


async def test_api_key_goes_to_authorization_header_only():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        return httpx.Response(
            200, json={"model": "m", "choices": [{"message": {"content": "ok"}}]}
        )

    await _complete(
        _provider(handler, environ={"WCA_PROVIDER_API_KEY": "sk-secret"})
    )
    assert seen["headers"]["authorization"] == "Bearer sk-secret"


async def test_text_response_is_parsed():
    response = await _complete(
        _provider(
            _ok(
                {"content": "你好"},
                usage={"prompt_tokens": 11, "completion_tokens": 3},
            )
        )
    )
    assert response.content == "你好"
    assert response.tool_calls == ()
    assert response.model == "m-real"
    assert response.finish_reason == "end_turn"
    assert response.usage.input_tokens == 11
    assert response.usage.output_tokens == 3
    assert response.usage.estimated is False


async def test_null_content_becomes_empty_string():
    response = await _complete(_provider(_ok({"content": None})))
    assert response.content == ""


async def test_tool_calls_are_parsed_into_objects():
    response = await _complete(
        _provider(
            _ok(
                {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": '{"path": "a.txt", "start_line": 2}',
                            },
                        }
                    ],
                },
                finish_reason="tool_calls",
            )
        )
    )
    assert response.finish_reason == "tool_use"
    call = response.tool_calls[0]
    assert (call.id, call.name) == ("call-1", "read_file")
    assert call.args == {"path": "a.txt", "start_line": 2}


async def test_tool_call_without_arguments_gets_empty_args():
    response = await _complete(
        _provider(
            _ok(
                {
                    "content": "",
                    "tool_calls": [{"id": "c", "function": {"name": "glob"}}],
                }
            )
        )
    )
    assert response.tool_calls[0].args == {}


async def test_length_finish_reason_maps_to_max_tokens():
    response = await _complete(
        _provider(_ok({"content": "被截断"}, finish_reason="length"))
    )
    assert response.finish_reason == "max_tokens"


async def test_missing_usage_is_estimated_and_flagged():
    response = await _complete(_provider(_ok({"content": "回答"})))
    assert response.usage.estimated is True
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0


async def test_cached_tokens_are_read_when_present():
    response = await _complete(
        _provider(
            _ok(
                {"content": "ok"},
                usage={
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "prompt_tokens_details": {"cached_tokens": 7},
                },
            )
        )
    )
    assert response.usage.cached_tokens == 7


async def test_invalid_tool_arguments_are_rejected():
    with pytest.raises(ProviderError) as exc:
        await _complete(
            _provider(
                _ok(
                    {
                        "content": "",
                        "tool_calls": [
                            {"id": "c", "function": {"name": "read_file", "arguments": "{oops"}}
                        ],
                    }
                )
            )
        )
    assert exc.value.code == "PROVIDER_BAD_RESPONSE"


async def test_tool_arguments_must_be_an_object():
    with pytest.raises(ProviderError) as exc:
        await _complete(
            _provider(
                _ok(
                    {
                        "content": "",
                        "tool_calls": [
                            {"id": "c", "function": {"name": "read_file", "arguments": "[1]"}}
                        ],
                    }
                )
            )
        )
    assert exc.value.code == "PROVIDER_BAD_RESPONSE"


async def test_tool_call_without_name_is_rejected():
    with pytest.raises(ProviderError) as exc:
        await _complete(
            _provider(
                _ok({"content": "", "tool_calls": [{"id": "c", "function": {}}]})
            )
        )
    assert exc.value.code == "PROVIDER_BAD_RESPONSE"


async def test_response_without_choices_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"model": "m"})

    with pytest.raises(ProviderError) as exc:
        await _complete(_provider(handler))
    assert exc.value.code == "PROVIDER_BAD_RESPONSE"


async def test_non_json_response_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway</html>")

    with pytest.raises(ProviderError) as exc:
        await _complete(_provider(handler))
    assert exc.value.code == "PROVIDER_BAD_RESPONSE"


@pytest.mark.parametrize(
    ("status", "code", "recoverable"),
    [
        (401, "AUTH_FAILED", False),
        (403, "AUTH_FAILED", False),
        (429, "RATE_LIMITED", True),
        (500, "PROVIDER_SERVER_ERROR", True),
        (503, "PROVIDER_SERVER_ERROR", True),
        (400, "PROVIDER_BAD_REQUEST", False),
    ],
)
async def test_http_errors_are_classified(status, code, recoverable):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "boom"})

    with pytest.raises(ProviderError) as exc:
        await _complete(_provider(handler))
    assert exc.value.code == code
    assert exc.value.recoverable is recoverable


async def test_error_message_never_carries_body_or_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "sk-secret 泄露在这里"})

    with pytest.raises(ProviderError) as exc:
        await _complete(_provider(handler, environ={"WCA_PROVIDER_API_KEY": "sk-secret"}))
    assert "sk-secret" not in str(exc.value)


async def test_timeout_is_recoverable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    with pytest.raises(ProviderError) as exc:
        await _complete(_provider(handler))
    assert exc.value.code == "PROVIDER_TIMEOUT"
    assert exc.value.recoverable is True


async def test_connection_failure_is_recoverable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderError) as exc:
        await _complete(_provider(handler))
    assert exc.value.code == "PROVIDER_UNREACHABLE"
    assert exc.value.recoverable is True


async def test_missing_base_url_or_model_fails_before_request():
    config = load_config(environ={}, secret_file=None)
    provider = OpenAIProvider(config)
    with pytest.raises(ProviderError) as exc:
        await _complete(provider)
    assert exc.value.code == "PROVIDER_MISCONFIGURED"


def _stream_handler(chunks: list[dict], *, status: int = 200):
    """把分片拼成 SSE 响应体（含 `[DONE]` 终止帧）。"""
    body = "".join(
        f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            text=body + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    return handler


async def _stream(provider: OpenAIProvider, **overrides):
    kwargs = {
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [],
        "model": "m",
        "temperature": 0.0,
        "max_tokens": 64,
        "timeout_s": 5,
    }
    kwargs.update(overrides)
    return [chunk async for chunk in provider.stream(**kwargs)]


async def test_stream_yields_text_deltas_and_a_done_response():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _stream_handler(
            [
                {"model": "m-real", "choices": [{"delta": {"content": "", "reasoning": "嗯"}}]},
                {"model": "m-real", "choices": [{"delta": {"content": "你"}}]},
                {
                    "model": "m-real",
                    "choices": [{"delta": {"content": "好"}, "finish_reason": "stop"}],
                },
                {
                    "model": "m-real",
                    "choices": [],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 2},
                },
            ]
        )(request)

    chunks = await _stream(_provider(handler))

    assert seen["body"]["stream"] is True
    assert seen["body"]["stream_options"] == {"include_usage": True}
    # 思考过程（reasoning）不是回复内容，不进分片
    assert [(chunk.type, chunk.text) for chunk in chunks[:2]] == [
        ("text_delta", "你"),
        ("text_delta", "好"),
    ]
    assert chunks[2].type == "usage"
    done = chunks[-1]
    assert done.type == "done"
    assert done.response.content == "你好"
    assert done.response.model == "m-real"
    assert done.response.finish_reason == "end_turn"
    assert (done.response.usage.input_tokens, done.response.usage.output_tokens) == (12, 2)
    assert done.response.usage.estimated is False


async def test_stream_assembles_tool_calls_across_chunks():
    chunks = await _stream(
        _provider(
            _stream_handler(
                [
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call-1",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path":',
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {"index": 0, "function": {"arguments": '"a.txt"}'}}
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    },
                ]
            )
        )
    )

    assert [chunk.type for chunk in chunks if chunk.type == "tool_call_delta"] == [
        "tool_call_delta",
        "tool_call_delta",
    ]
    done = chunks[-1]
    assert done.response.finish_reason == "tool_use"
    call = done.response.tool_calls[0]
    assert (call.id, call.name, call.args) == ("call-1", "read_file", {"path": "a.txt"})


async def test_stream_http_error_is_classified():
    with pytest.raises(ProviderError) as exc:
        await _stream(_provider(_stream_handler([], status=500)))
    assert exc.value.code == "PROVIDER_SERVER_ERROR"

