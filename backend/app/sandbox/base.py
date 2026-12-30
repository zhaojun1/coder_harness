"""执行世界 seam（F-09）。

工具层只通过这个接口碰文件与进程（ADR-04）；container / host 两个实现切换时
不改工具层代码。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

Mode = Literal["container", "host"]
NetPolicy = Literal["deny", "allow"]
KilledReason = Literal["timeout", "oom", "cancelled", "pids_limit"]


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    truncated: bool
    killed_reason: KilledReason | None = None


class ExecutionWorld(Protocol):
    def mode(self) -> Mode: ...

    async def run(
        self,
        cmd: str,
        *,
        cwd: str,
        timeout: int,
        env: dict[str, str] | None = None,
        net: NetPolicy = "deny",
        on_output: Callable[[str], None] | None = None,
    ) -> ExecResult: ...

    async def read(self, path: str) -> bytes: ...

    async def write(self, path: str, data: bytes) -> None: ...
