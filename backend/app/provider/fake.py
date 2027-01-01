"""假 provider：没有模型时把引擎与 SSE 跑通（F-55 / F-02 / F-03 的验证用）。

它只用于测试与手工验证，不能当降级模型用；真实 provider 见 `app.provider.openai`。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from app.provider.base import ProviderResponse, ToolCall, Usage

ScriptItem = ProviderResponse | Callable[[list[dict[str, Any]]], ProviderResponse]


class ScriptedProvider:
    """按脚本依次返回响应；脚本用完后返回固定文本，并记录每次请求。"""

    def __init__(self, script: Sequence[ScriptItem] = ()) -> None:
        self._script = list(script)
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append(
            {
                "messages": list(messages),
                "tools": list(tools),
                "model": model,
                "max_tokens": max_tokens,
            }
        )
        if not self._script:
            return ProviderResponse(content="（假 provider：脚本已用完）", model="fake")
        item = self._script.pop(0)
        return item(list(messages)) if callable(item) else item


def demo_script() -> list[ScriptItem]:
    """手工验证用：先 glob 一次，再根据工具结果作答。"""

    def first(messages: list[dict[str, Any]]) -> ProviderResponse:
        return ProviderResponse(
            content="",
            tool_calls=(
                ToolCall(
                    id="call-1",
                    name="glob",
                    args={"pattern": "**/*", "max_results": 20},
                ),
            ),
            usage=Usage(input_tokens=10, output_tokens=5),
            model="fake",
            finish_reason="tool_use",
        )

    def second(messages: list[dict[str, Any]]) -> ProviderResponse:
        last = next((item for item in reversed(messages) if item["role"] == "tool"), None)
        body = (last or {}).get("content", "")
        return ProviderResponse(
            content=f"工作区文件如下：\n{body}" if body else "没有拿到工具结果",
            usage=Usage(input_tokens=20, output_tokens=15),
            model="fake",
        )

    return [first, second]
