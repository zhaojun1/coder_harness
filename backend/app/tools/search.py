"""检索工具：glob / grep（F-58）。

检索经执行世界里的 ripgrep 完成，工具层不直接碰文件系统。
"""

from __future__ import annotations

import shlex
from typing import Any

from app.safety import PathDenied, check_path, read_denied_globs
from app.sandbox import SandboxError
from app.tools.base import ToolContext, ToolDefinition, ToolOutput

_SEARCH_TIMEOUT_S = 60


def _denied(exc: PathDenied) -> ToolOutput:
    return ToolOutput(
        ok=False, text=f"{exc.code}: {exc.message}", meta={"code": exc.code}
    )


def _quote_all(parts: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in parts)


def _exclude_args(protect_globs: tuple[str, ...]) -> list[str]:
    """rg 递归检索不过 check_path，必须自己排除读被拒的文件（M0-SEC H4）。

    rg 默认跳过隐藏文件，但 `.env` 这类保护不能靠 rg 的默认行为兜底。
    """
    args: list[str] = []
    for pattern in read_denied_globs(protect_globs):
        # 形如 `.env*` 的裸模式要同时排除任意层级：`!**/.env*`
        args += ["--glob", f"!{pattern}"]
        if "/" not in pattern:
            args += ["--glob", f"!**/{pattern}"]
    return args


class GlobTool:
    name = "glob"
    risk = "readonly"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "按文件名模式列文件（按修改时间倒序）。"
                "先 glob 定位文件，再 grep 定位行，最后 read_file 读范围。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "glob 模式，如 **/*.py"},
                    "path": {"type": "string", "default": "."},
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 1000,
                        "default": 200,
                    },
                },
                "required": ["pattern"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        try:
            resolved = check_path(
                ctx.host_workdir,
                args.get("path", "."),
                access="read",
                max_file_bytes=ctx.max_file_bytes,
                extra_protect_globs=ctx.protect_globs,
            )
        except PathDenied as exc:
            return _denied(exc)

        command = _quote_all(
            ["rg", "--files", "--sortr", "modified", "--glob", args["pattern"]]
            + _exclude_args(ctx.protect_globs)
            + ["--", ctx.relative(resolved)]
        )
        try:
            result = await ctx.world.run(
                command, cwd=ctx.workdir, timeout=_SEARCH_TIMEOUT_S
            )
        except SandboxError as exc:
            return ToolOutput(
                ok=False, text=str(exc), meta={"code": "SANDBOX_UNAVAILABLE"}
            )

        if result.exit_code not in (0, 1):
            return ToolOutput(
                ok=False, text=f"glob 失败：{result.stderr.strip() or result.stdout.strip()}"
            )
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            return ToolOutput(ok=True, text="没有匹配的文件", meta={"count": 0})

        limit = args.get("max_results", 200)
        truncated = len(lines) > limit
        selected = lines[:limit]
        text = "\n".join(selected)
        if truncated:
            text += f"\n… 结果已截断（共 {len(lines)} 个），请缩小 path 或 pattern"
        return ToolOutput(
            ok=True, text=text, truncated=truncated, meta={"count": len(selected)}
        )


class GrepTool:
    name = "grep"
    risk = "readonly"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="按正则搜文件内容，返回 path:line: content。定位到行后再用 read_file 读上下文。",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "正则表达式"},
                    "path": {"type": "string", "default": "."},
                    "glob": {"type": "string", "description": "文件名过滤，如 *.py"},
                    "case_insensitive": {"type": "boolean", "default": False},
                    "context_lines": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 10,
                        "default": 0,
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 100,
                    },
                },
                "required": ["pattern"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        try:
            resolved = check_path(
                ctx.host_workdir,
                args.get("path", "."),
                access="read",
                max_file_bytes=ctx.max_file_bytes,
                extra_protect_globs=ctx.protect_globs,
            )
        except PathDenied as exc:
            return _denied(exc)

        parts = ["rg", "--line-number", "--no-heading", "--color", "never"]
        if args.get("case_insensitive"):
            parts.append("--ignore-case")
        if args.get("glob"):
            parts += ["--glob", args["glob"]]
        if args.get("context_lines"):
            parts += ["--context", str(args["context_lines"])]
        parts += _exclude_args(ctx.protect_globs)
        # `--` 之后一律当字面量：否则 pattern=`--pre=<cmd>` 会让 rg 执行命令
        parts += ["--", args["pattern"], ctx.relative(resolved)]

        try:
            result = await ctx.world.run(
                _quote_all(parts), cwd=ctx.workdir, timeout=_SEARCH_TIMEOUT_S
            )
        except SandboxError as exc:
            return ToolOutput(
                ok=False, text=str(exc), meta={"code": "SANDBOX_UNAVAILABLE"}
            )

        if result.exit_code not in (0, 1):
            # 2 = 正则非法等错误，把 rg 的原始报错回给模型
            return ToolOutput(ok=False, text=f"grep 失败：{result.stderr.strip()}")
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            return ToolOutput(ok=True, text="没有匹配", meta={"count": 0})

        limit = args.get("max_results", 100)
        truncated = len(lines) > limit
        text = "\n".join(lines[:limit])
        if truncated:
            text += f"\n… 结果已截断（共 {len(lines)} 条），请缩小 path 或 pattern"
        return ToolOutput(
            ok=True, text=text, truncated=truncated, meta={"count": min(len(lines), limit)}
        )
