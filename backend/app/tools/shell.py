"""bash 工具（F-59）：只经执行世界执行，工具内部不直接起进程。"""

from __future__ import annotations

from typing import Any

from app.safety import PathDenied, check_path
from app.sandbox import SandboxError
from app.tools.base import ToolContext, ToolDefinition, ToolOutput, truncate_text

_KILLED_TEXT = {
    "timeout": "命令超时被终止",
    "oom": "内存不足被终止",
    "pids_limit": "进程数超限被拦",
    "cancelled": "命令已取消",
}


class BashTool:
    name = "bash"
    risk = "high_risk"
    # 中断时允许取消：执行世界会杀掉整个进程组（F-06）
    interruptible = True

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "在执行世界里执行 shell 命令，用于构建、测试、git 等文件工具做不了的事。"
                "命令风险由安全网关判定，工具本身不判断权限。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
                    "timeout_s": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 600,
                        "default": 120,
                    },
                    "cwd": {
                        "type": "string",
                        "default": ".",
                        "description": "相对工作区的子目录",
                    },
                    "max_output_bytes": {"type": "integer", "minimum": 1, "default": 32768},
                },
                "required": ["command"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        try:
            resolved = check_path(
                ctx.host_workdir,
                args.get("cwd", "."),
                access="read",
                max_file_bytes=ctx.max_file_bytes,
                extra_protect_globs=ctx.protect_globs,
            )
        except PathDenied as exc:
            return ToolOutput(
                ok=False, text=f"{exc.code}: {exc.message}", meta={"code": exc.code}
            )

        timeout = args.get("timeout_s", ctx.bash_timeout_s)
        run_kwargs: dict[str, Any] = {}
        if ctx.output_callback is not None:
            run_kwargs["on_output"] = ctx.output_callback
        try:
            result = await ctx.world.run(
                args["command"],
                cwd=ctx.world_path(resolved),
                timeout=timeout,
                **run_kwargs,
            )
        except SandboxError as exc:
            return ToolOutput(
                ok=False, text=str(exc), meta={"code": "SANDBOX_UNAVAILABLE"}
            )

        body = result.stdout
        if result.stderr:
            body += f"\n[stderr]\n{result.stderr}"
        text, truncated = truncate_text(body, args.get("max_output_bytes", ctx.max_output_bytes))
        truncated = truncated or result.truncated
        meta = {
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "killed_reason": result.killed_reason,
        }

        if result.killed_reason is not None:
            if result.killed_reason == "timeout":
                reason = f"命令超时 {timeout} 秒被终止"
            else:
                reason = _KILLED_TEXT.get(result.killed_reason, result.killed_reason)
            return ToolOutput(
                ok=False, text=f"{reason}\n{text}", truncated=truncated, meta=meta
            )
        # 非零退出码不等于失败：命令可能"成功执行但返回非零"，由模型读 exit_code 判断
        return ToolOutput(ok=True, text=text, truncated=truncated, meta=meta)
