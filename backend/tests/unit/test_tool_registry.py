"""F-56 注册表：注册、发现、参数校验、未知工具。"""

from __future__ import annotations

import pytest

from app.tools import ToolDefinition, ToolOutput, ToolRegistry, build_default_registry

pytestmark = pytest.mark.unit


class EchoTool:
    name = "echo"
    risk = "readonly"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="echo",
            description="回显文本",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "times": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                },
                "required": ["text"],
            },
            risk="readonly",
        )

    async def execute(self, ctx, args) -> ToolOutput:
        return ToolOutput(ok=True, text=args["text"] * args.get("times", 1))


def test_default_registry_has_m0_tools():
    names = {definition.name for definition in build_default_registry().list_definitions()}
    assert names == {
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "bash",
        "todo_write",
        "compact",
        "read_skill",
        "subagent",
    }


def test_duplicate_registration_rejected():
    registry = ToolRegistry()
    registry.register(EchoTool())
    with pytest.raises(ValueError):
        registry.register(EchoTool())


async def test_unknown_tool_lists_available(tool_ctx):
    result = await build_default_registry().dispatch("nope", tool_ctx, {})
    assert result.ok is False
    assert "read_file" in result.text


async def test_missing_required_argument(tool_ctx):
    registry = ToolRegistry()
    registry.register(EchoTool())
    result = await registry.dispatch("echo", tool_ctx, {})
    assert result.ok is False
    assert "缺少必填参数 text" in result.text


async def test_type_error_reported_per_field(tool_ctx):
    registry = ToolRegistry()
    registry.register(EchoTool())
    result = await registry.dispatch("echo", tool_ctx, {"text": 1})
    assert result.ok is False
    assert "text 必须是字符串" in result.text


async def test_range_violation_reported(tool_ctx):
    registry = ToolRegistry()
    registry.register(EchoTool())
    result = await registry.dispatch("echo", tool_ctx, {"text": "a", "times": 9})
    assert result.ok is False
    assert "times 不能大于 3" in result.text


async def test_unknown_argument_reported(tool_ctx):
    registry = ToolRegistry()
    registry.register(EchoTool())
    result = await registry.dispatch("echo", tool_ctx, {"text": "a", "bogus": 1})
    assert result.ok is False
    assert "未知参数 bogus" in result.text


async def test_defaults_are_applied(tool_ctx):
    registry = ToolRegistry()
    registry.register(EchoTool())
    result = await registry.dispatch("echo", tool_ctx, {"text": "ab"})
    assert result.ok is True
    assert result.text == "ab"
