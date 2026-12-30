"""工具注册表与分发（F-56）：新增工具不改引擎代码。"""

from __future__ import annotations

from typing import Any

from app.tools.base import Tool, ToolContext, ToolDefinition, ToolOutput, apply_defaults, validate_args


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具重复注册：{tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def list_definitions(self) -> list[ToolDefinition]:
        return [self._tools[name].definition() for name in sorted(self._tools)]

    async def dispatch(
        self, name: str, ctx: ToolContext, args: dict[str, Any]
    ) -> ToolOutput:
        tool = self._tools.get(name)
        if tool is None:
            available = "、".join(sorted(self._tools)) or "（无）"
            return ToolOutput(ok=False, text=f"未知工具 {name}，可用：{available}")

        schema = tool.definition().parameters
        merged = apply_defaults(schema, args)
        errors = validate_args(schema, merged)
        if errors:
            return ToolOutput(ok=False, text="参数不合法：" + "；".join(errors))
        return await tool.execute(ctx, merged)
