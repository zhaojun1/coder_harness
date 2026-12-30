"""假 provider 与工具 spec：脚本按序返回、记录请求、OpenAI function calling 形状。"""

from __future__ import annotations

import pytest

from app.provider.base import ProviderResponse, tool_specs
from app.provider.fake import ScriptedProvider, demo_script
from app.tools.base import ToolDefinition

pytestmark = pytest.mark.unit


def _definition() -> ToolDefinition:
    return ToolDefinition(
        name="read_file",
        description="读文件",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        risk="readonly",
    )


async def test_script_is_returned_in_order():
    provider = ScriptedProvider(
        [
            ProviderResponse(content="第一"),
            ProviderResponse(content="第二"),
        ]
    )
    first = await provider.complete(
        messages=[], tools=[], model="m", temperature=0.0, max_tokens=1, timeout_s=1
    )
    second = await provider.complete(
        messages=[], tools=[], model="m", temperature=0.0, max_tokens=1, timeout_s=1
    )
    assert (first.content, second.content) == ("第一", "第二")


async def test_exhausted_script_returns_placeholder():
    provider = ScriptedProvider()
    response = await provider.complete(
        messages=[], tools=[], model="m", temperature=0.0, max_tokens=1, timeout_s=1
    )
    assert "脚本已用完" in response.content
    assert response.finish_reason == "end_turn"


async def test_callable_item_receives_messages():
    def reply(messages):
        return ProviderResponse(content=f"看到 {len(messages)} 条消息")

    provider = ScriptedProvider([reply])
    response = await provider.complete(
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        model="m",
        temperature=0.0,
        max_tokens=1,
        timeout_s=1,
    )
    assert response.content == "看到 1 条消息"


async def test_requests_are_recorded():
    provider = ScriptedProvider([ProviderResponse(content="ok")])
    await provider.complete(
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"type": "function"}],
        model="qwen3:latest",
        temperature=0.0,
        max_tokens=1,
        timeout_s=1,
    )
    assert provider.calls[0]["model"] == "qwen3:latest"
    assert provider.calls[0]["tools"] == [{"type": "function"}]


def test_tool_specs_use_function_calling_shape():
    specs = tool_specs([_definition()])
    assert specs == [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "读文件",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            },
        }
    ]


async def test_demo_script_calls_glob_then_answers():
    provider = ScriptedProvider(demo_script())
    first = await provider.complete(
        messages=[], tools=[], model="m", temperature=0.0, max_tokens=1, timeout_s=1
    )
    assert first.tool_calls[0].name == "glob"
    assert first.finish_reason == "tool_use"

    second = await provider.complete(
        messages=[{"role": "tool", "tool_call_id": "call-1", "content": "a.txt"}],
        tools=[],
        model="m",
        temperature=0.0,
        max_tokens=1,
        timeout_s=1,
    )
    assert "a.txt" in second.content
    assert second.tool_calls == ()
