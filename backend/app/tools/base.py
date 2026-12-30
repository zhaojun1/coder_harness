"""工具协议与公共结构（F-56）。"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

from app.sandbox.base import ExecutionWorld

Risk = Literal["readonly", "workspace_write", "high_risk"]


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]
    risk: Risk


@dataclass
class ToolOutput:
    ok: bool
    text: str
    truncated: bool = False
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


class Tool(Protocol):
    name: str
    risk: Risk

    def definition(self) -> ToolDefinition: ...

    async def execute(self, ctx: "ToolContext", args: dict[str, Any]) -> ToolOutput: ...


@dataclass
class ReadTracker:
    """记录本会话读过哪些文件，支撑"先读后改"。"""

    _read: set[str] = field(default_factory=set)

    def mark(self, path: str) -> None:
        self._read.add(path)

    def has_read(self, path: str) -> bool:
        return path in self._read


@dataclass
class ToolContext:
    session_id: str
    turn_id: str
    step: int
    workdir: str  # 执行世界里的工作区根（容器内为 /workspace）
    host_workdir: str  # 宿主工作区根，路径沙箱按它校验
    world: ExecutionWorld
    read_tracker: ReadTracker
    max_output_bytes: int = 32768
    read_default_lines: int = 200
    bash_timeout_s: int = 120
    max_file_bytes: int = 5 * 1024 * 1024
    protect_globs: tuple[str, ...] = ()
    # F-43：命令输出的实时展示回调（只服务只读终端，不影响工具输出）
    output_callback: Callable[[str], None] | None = None
    # F-29：compact 工具转发的引擎压缩回调（引擎注入，工具层不调 provider）
    compact_callback: Callable[[str], Awaitable[ToolOutput]] | None = None
    # F-62：subagent 工具转发的引擎隔离子循环（只读工具、结果摘要返回）
    subagent_callback: Callable[[str, int], Awaitable[ToolOutput]] | None = None
    # F-30：本会话已加载过的技能名与 token 合计（引擎从事件投影，工具据此判上限）
    loaded_skills: tuple[str, ...] = ()
    loaded_skill_tokens: int = 0

    def host_root(self) -> Path:
        return Path(os.path.realpath(self.host_workdir))

    def world_path(self, resolved_host: Path) -> str:
        """把宿主真实路径换成执行世界认的路径。"""
        if self.world.mode() == "container":
            relative = resolved_host.relative_to(self.host_root())
            return str(PurePosixPath(self.workdir) / relative.as_posix())
        return str(resolved_host)

    def relative(self, resolved_host: Path) -> str:
        relative = resolved_host.relative_to(self.host_root()).as_posix()
        return relative or "."


def truncate_text(text: str, limit: int) -> tuple[str, bool]:
    """head + tail 截断，并写明省略了多少字节（否则模型会以为看到了全文）。"""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, False
    half = max(limit // 2, 1)
    head = data[:half].decode("utf-8", "ignore")
    tail = data[-half:].decode("utf-8", "ignore")
    omitted = len(data) - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
    return f"{head}\n… [{omitted} bytes omitted] …\n{tail}", True


def validate_args(schema: dict[str, Any], args: dict[str, Any]) -> list[str]:
    """够用的 JSON Schema 子集校验：required / type / minimum / maximum / enum / 未知参数。"""
    errors: list[str] = []
    properties: dict[str, Any] = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in args:
            errors.append(f"缺少必填参数 {name}")
    for name, value in args.items():
        spec = properties.get(name)
        if spec is None:
            errors.append(f"未知参数 {name}")
            continue
        expected = spec.get("type")
        if expected == "string" and not isinstance(value, str):
            errors.append(f"{name} 必须是字符串")
        elif expected == "integer" and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            errors.append(f"{name} 必须是整数")
        elif expected == "boolean" and not isinstance(value, bool):
            errors.append(f"{name} 必须是布尔值")
        elif expected == "array" and not isinstance(value, list):
            errors.append(f"{name} 必须是数组")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in spec and value < spec["minimum"]:
                errors.append(f"{name} 不能小于 {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                errors.append(f"{name} 不能大于 {spec['maximum']}")
        if "enum" in spec and value not in spec["enum"]:
            errors.append(f"{name} 只能取 {spec['enum']}")
    return errors


def apply_defaults(schema: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    merged = dict(args)
    for name, spec in schema.get("properties", {}).items():
        if name not in merged and "default" in spec:
            merged[name] = spec["default"]
    return merged
