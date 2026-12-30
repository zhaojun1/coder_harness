"""文件工具：read_file（F-57）、write_file / edit_file（F-22）。"""

from __future__ import annotations

from typing import Any

from app.safety import PathDenied, check_path
from app.tools.base import ToolContext, ToolDefinition, ToolOutput, truncate_text


def _denied(exc: PathDenied) -> ToolOutput:
    return ToolOutput(
        ok=False, text=f"{exc.code}: {exc.message}", meta={"code": exc.code}
    )


class ReadFileTool:
    name = "read_file"
    risk = "readonly"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "读工作区内的文本文件，返回带行号的片段。"
                "先用 glob 定位文件、grep 定位行，再读范围，不要一上来读整个大文件。"
                "改文件前必须先读它。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对工作区的文件路径"},
                    "start_line": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "起始行（1-based，含）",
                    },
                    "end_line": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "结束行（1-based，含）",
                    },
                },
                "required": ["path"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        path = args["path"]
        try:
            resolved = check_path(
                ctx.host_workdir,
                path,
                access="read",
                max_file_bytes=ctx.max_file_bytes,
                extra_protect_globs=ctx.protect_globs,
            )
        except PathDenied as exc:
            return _denied(exc)

        try:
            data = await ctx.world.read(ctx.world_path(resolved))
        except FileNotFoundError:
            return ToolOutput(ok=False, text=f"文件不存在：{path}")
        except IsADirectoryError:
            return ToolOutput(ok=False, text=f"{path} 是目录，请用 glob 列出文件")
        if b"\x00" in data[:8192]:
            return ToolOutput(ok=False, text=f"{path} 是二进制文件，请用 bash 处理")

        lines = data.decode("utf-8", "replace").splitlines()
        total = len(lines)
        start = args.get("start_line") or 1
        end = args.get("end_line") or min(total, start + ctx.read_default_lines - 1)
        if start > total:
            return ToolOutput(ok=False, text=f"start_line={start} 超出文件总行数 {total}")
        if end < start:
            return ToolOutput(ok=False, text=f"end_line={end} 不能小于 start_line={start}")
        end = min(end, total)

        selected = lines[start - 1 : end]
        body = "\n".join(
            f"{number:>4} | {line}" for number, line in enumerate(selected, start=start)
        )
        text, truncated = truncate_text(body, ctx.max_output_bytes)
        truncated = truncated or end < total
        if end < total:
            text += f"\n… 共 {total} 行，已返回 {start}-{end} 行；用 start_line={end + 1} 续读"

        ctx.read_tracker.mark(str(resolved))
        return ToolOutput(
            ok=True,
            text=text,
            truncated=truncated,
            meta={"total_lines": total, "returned_range": [start, end]},
        )


class WriteFileTool:
    name = "write_file"
    risk = "workspace_write"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "新建或整体覆盖工作区内的文件。"
                "覆盖已存在的文件前必须先 read_file 确认当前内容，否则会被拒绝。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对工作区的文件路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        path = args["path"]
        try:
            resolved = check_path(
                ctx.host_workdir,
                path,
                access="write",
                max_file_bytes=ctx.max_file_bytes,
                extra_protect_globs=ctx.protect_globs,
            )
        except PathDenied as exc:
            return _denied(exc)

        if resolved.exists() and not ctx.read_tracker.has_read(str(resolved)):
            return ToolOutput(
                ok=False,
                text=f"{path} 已存在且本会话未读过，请先 read_file 确认当前内容再覆盖",
            )
        data = args["content"].encode("utf-8")
        if len(data) > ctx.max_file_bytes:
            return ToolOutput(
                ok=False, text=f"内容 {len(data)} 字节超过上限 {ctx.max_file_bytes}"
            )

        await ctx.world.write(ctx.world_path(resolved), data)
        ctx.read_tracker.mark(str(resolved))
        return ToolOutput(
            ok=True,
            text=f"已写入 {path}（{len(data)} 字节）",
            artifacts=[{"type": "diff", "ref": path}],
            meta={"bytes_written": len(data)},
        )


class EditFileTool:
    name = "edit_file"
    risk = "workspace_write"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "对已读过的文件做精确替换。old_string 必须与文件内容完全一致；"
                "片段不唯一时补充上下文或用 replace_all。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string", "description": "要被替换的原文"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean", "default": False},
                },
                "required": ["path", "old_string", "new_string"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        path = args["path"]
        old_string = args["old_string"]
        if not old_string:
            return ToolOutput(ok=False, text="old_string 不能为空")
        try:
            resolved = check_path(
                ctx.host_workdir,
                path,
                access="write",
                max_file_bytes=ctx.max_file_bytes,
                extra_protect_globs=ctx.protect_globs,
            )
        except PathDenied as exc:
            return _denied(exc)

        if not resolved.exists():
            return ToolOutput(ok=False, text=f"文件不存在：{path}")
        if not ctx.read_tracker.has_read(str(resolved)):
            return ToolOutput(
                ok=False, text=f"必须先 read_file 读过 {path} 才能改它"
            )

        data = await ctx.world.read(ctx.world_path(resolved))
        text = data.decode("utf-8", "replace")
        count = text.count(old_string)
        if count == 0:
            return ToolOutput(
                ok=False, text="未找到该片段，可能是行号或缩进与文件不一致"
            )
        replace_all = args.get("replace_all", False)
        if count > 1 and not replace_all:
            return ToolOutput(
                ok=False,
                text=f"该片段出现 {count} 次，请补充上下文或用 replace_all=true",
            )

        new_text = text.replace(old_string, args["new_string"]) if replace_all else text.replace(
            old_string, args["new_string"], 1
        )
        await ctx.world.write(ctx.world_path(resolved), new_text.encode("utf-8"))
        replaced = count if replace_all else 1
        return ToolOutput(
            ok=True,
            text=f"已修改 {path}（替换 {replaced} 处）",
            artifacts=[{"type": "diff", "ref": path}],
            meta={"replacements": replaced},
        )
