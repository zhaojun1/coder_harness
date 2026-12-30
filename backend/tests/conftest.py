"""跨层共享夹具。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import AppConfig, load_config
from app.sandbox import ExecResult
from app.tools import ReadTracker, ToolContext


@pytest.fixture()
def default_config() -> AppConfig:
    """隔离环境变量与密钥文件的默认配置。"""
    return load_config(environ={}, secret_file=None)


class FakeWorld:
    """宿主机文件系统上的假执行世界：读写直接落盘，run 只记录调用。"""

    def __init__(self, mode: str = "host") -> None:
        self.mode_name = mode
        self.runs: list[dict] = []

    def mode(self) -> str:
        return self.mode_name

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        self.runs.append({"cmd": cmd, "cwd": cwd, "timeout": timeout})
        return ExecResult(
            exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False
        )

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


@pytest.fixture()
def fake_world() -> FakeWorld:
    return FakeWorld()


@pytest.fixture()
def tool_ctx(tmp_path, fake_world) -> ToolContext:
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    return ToolContext(
        session_id="s-test",
        turn_id="t-test",
        step=1,
        workdir=str(workdir),
        host_workdir=str(workdir),
        world=fake_world,
        read_tracker=ReadTracker(),
    )
