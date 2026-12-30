"""subagent 工具（F-62）：只读并行探路，结果摘要回主上下文，中间过程不外泄。

工具本身只做参数校验与转发；真正的隔离子循环、只读工具限制、模型调用与
trace span 由引擎通过 `ToolContext.subagent_callback` 完成（05-tools.md 3.10）。
"""

from __future__ import annotations

from typing import Any

from app.tools.base import ToolContext, ToolDefinition, ToolOutput

SUBAGENT_DEFAULT_MAX_STEPS = 10
SUBAGENT_MAX_STEPS = 30


class SubagentTool:
    name = "subagent"
    risk = "readonly"
    # 子代理可能跑多步模型调用，允许中断传到引擎（杀掉子循环）
    interruptible = True

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "派一个只读子代理去探查一个独立问题（例如搜代码、定位实现、收集证据），"
                "只返回简洁结论与依据，中间过程不进入主上下文。"
                "子代理只能使用只读工具，不能改文件或执行高危命令；适合并行分头查证。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "要探查的问题（写清目标与期望输出）",
                    },
                    "max_steps": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": SUBAGENT_MAX_STEPS,
                        "default": SUBAGENT_DEFAULT_MAX_STEPS,
                        "description": "子代理最多执行的步数（默认 10，上限 30）",
                    },
                },
                "required": ["task"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        if ctx.subagent_callback is None:
            return ToolOutput(ok=False, text="当前环境不支持 subagent")
        task = str(args["task"]).strip()
        if not task:
            return ToolOutput(ok=False, text="task 不能为空")
        max_steps = int(args.get("max_steps", SUBAGENT_DEFAULT_MAX_STEPS))
        return await ctx.subagent_callback(task, max_steps)
