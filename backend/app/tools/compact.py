"""compact 工具（F-29）：模型在阶段边界主动触发一次上下文压缩。

工具本身只做参数校验与转发；真正调用模型、自检与落事件由引擎通过
`ToolContext.compact_callback` 完成（摘要模板与自检见 04-engine-context.md 3.3）。
"""

from __future__ import annotations

from typing import Any

from app.tools.base import ToolContext, ToolDefinition, ToolOutput


class CompactTool:
    name = "compact"
    risk = "readonly"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "主动压缩上下文：把较早步骤整理成固定六段摘要，保留最近若干步原始结果。"
                "在完成一个阶段、定位完问题或准备切换子任务时调用，避免上下文变长后丢失关键信息。"
                "reason 可选，说明为什么现在压缩。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "为什么现在压缩（可选）",
                    }
                },
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        if ctx.compact_callback is None:
            return ToolOutput(ok=False, text="当前环境不支持上下文压缩")
        reason = str(args.get("reason") or "")
        return await ctx.compact_callback(reason)
