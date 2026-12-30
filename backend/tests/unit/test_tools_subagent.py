"""F-62 subagent 工具：参数校验、只读风险、转交引擎回调。"""

from __future__ import annotations

import pytest

from app.tools import SubagentTool, ToolContext, ToolOutput
from app.tools.base import ReadTracker

pytestmark = pytest.mark.unit


async def test_subagent_schema_defaults_and_limits(tool_ctx):
    tool = SubagentTool()
    definition = tool.definition()
    assert definition.risk == "readonly"
    props = definition.parameters["properties"]
    assert props["task"]["type"] == "string"
    assert props["max_steps"]["default"] == 10
    assert props["max_steps"]["maximum"] == 30

    calls: list[tuple[str, int]] = []

    async def callback(task: str, max_steps: int) -> ToolOutput:
        calls.append((task, max_steps))
        return ToolOutput(ok=True, text="结论")

    tool_ctx.subagent_callback = callback
    result = await tool.execute(tool_ctx, {"task": "查一下"})
    assert result.ok is True
    assert result.text == "结论"
    assert calls == [("查一下", 10)]

    result = await tool.execute(tool_ctx, {"task": "再查", "max_steps": 3})
    assert calls[-1] == ("再查", 3)


async def test_subagent_without_callback_or_empty_task_fails(tool_ctx):
    tool = SubagentTool()
    assert (await tool.execute(tool_ctx, {"task": "查"})).ok is False

    async def callback(task: str, max_steps: int) -> ToolOutput:
        return ToolOutput(ok=True, text="ok")

    tool_ctx.subagent_callback = callback
    result = await tool.execute(tool_ctx, {"task": "   "})
    assert result.ok is False
    assert "task" in result.text


async def test_subagent_rejects_out_of_range_max_steps(tool_ctx):
    from app.tools import build_default_registry

    result = await build_default_registry().dispatch(
        "subagent", tool_ctx, {"task": "x", "max_steps": 31}
    )
    assert result.ok is False
    assert "max_steps" in result.text
