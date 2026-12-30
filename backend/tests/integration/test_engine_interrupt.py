"""F-06 中断：请求模型时取消、bash 被杀并落 cancelled、文件工具做完再收尾。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, StreamChunk, ToolCall
from app.sandbox import ExecResult
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class FakeWorld:
    """读写落盘；`run` 永远挂起（正在跑的 bash），`read` 可挂在闸门上（慢文件工具）。"""

    def __init__(self) -> None:
        self.runs: list[str] = []
        self.gate_read = False
        self.read_started = asyncio.Event()
        self.release = asyncio.Event()

    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        self.runs.append(cmd)
        await asyncio.Event().wait()
        raise AssertionError("不应走到这里")

    async def read(self, path: str) -> bytes:
        if self.gate_read:
            self.read_started.set()
            await self.release.wait()
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class FakeSandbox:
    def __init__(self, world: FakeWorld) -> None:
        self._world = world

    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return self._world


class HangingProvider:
    """`stream()` 挂起不返回，模拟正在请求模型。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def complete(self, **kwargs) -> ProviderResponse:
        raise AssertionError("引擎应走 stream()")

    async def stream(self, **kwargs):
        self.started.set()
        await asyncio.Event().wait()
        yield StreamChunk(type="done", response=ProviderResponse(content="", model="fake"))


class ScriptProvider:
    """按脚本依次返回响应。"""

    def __init__(self, script: list[ProviderResponse]) -> None:
        self._script = list(script)

    async def complete(self, **kwargs) -> ProviderResponse:
        return self._script.pop(0)


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    (path / "a.txt").write_text("第一行\n", encoding="utf-8")
    return path


def _engine(workspace, provider, world=None):
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(world or FakeWorld()),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
    )
    return store, session, engine


def _tool_call(name: str, args: dict, call_id: str = "c1") -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
    )


async def test_interrupt_while_requesting_model(workspace):
    provider = HangingProvider()
    store, session, engine = _engine(workspace, provider)
    turn_id, _ = engine.begin_turn(session.id, "你好")
    task = asyncio.create_task(engine.run_turn(session.id, turn_id))
    await asyncio.wait_for(provider.started.wait(), timeout=5)

    assert engine.interrupt(session.id) == turn_id
    await asyncio.wait_for(task, timeout=5)

    # 请求模型时中断：没有 assistant/message，直接落 turn/interrupted
    assert [event.type for event in session.events] == [
        "session/created",
        "user/message",
        "turn/started",
        "budget/updated",
        "turn/interrupted",
    ]
    assert session.events[-1].payload == {
        "turn_id": turn_id,
        "at_step": 1,
        "reason": "user_interrupt",
    }
    assert session.active_turn_id is None
    # 轮次已收尾，可以继续发消息
    engine.begin_turn(session.id, "再来一句")


async def test_interrupt_cancels_running_bash(workspace):
    world = FakeWorld()
    store, session, engine = _engine(
        workspace,
        ScriptProvider([_tool_call("bash", {"command": "sleep 30"})]),
        world,
    )
    turn_id, _ = engine.begin_turn(session.id, "跑个命令")
    task = asyncio.create_task(engine.run_turn(session.id, turn_id))
    while not world.runs:
        await asyncio.sleep(0.01)

    engine.interrupt(session.id)
    await asyncio.wait_for(task, timeout=5)

    types = [event.type for event in session.events]
    assert types[-3:] == ["tool/call_finished", "budget/updated", "turn/interrupted"]
    finished = session.events[-3].payload
    assert finished["ok"] is False
    assert finished["reason"] == "cancelled"
    assert session.active_turn_id is None


async def test_interrupt_waits_for_file_tool_then_stops_turn(workspace):
    """文件工具不中断（原子性优先）：等它做完、落正常结果，再收尾。"""
    world = FakeWorld()
    world.gate_read = True
    store, session, engine = _engine(
        workspace,
        ScriptProvider([_tool_call("read_file", {"path": "a.txt"})]),
        world,
    )
    turn_id, _ = engine.begin_turn(session.id, "读文件")
    task = asyncio.create_task(engine.run_turn(session.id, turn_id))
    await asyncio.wait_for(world.read_started.wait(), timeout=5)

    engine.interrupt(session.id)
    await asyncio.sleep(0.05)
    assert not task.done()
    assert not any(event.type == "tool/call_finished" for event in session.events)

    world.release.set()
    await asyncio.wait_for(task, timeout=5)

    types = [event.type for event in session.events]
    assert types[-3:] == ["tool/call_finished", "budget/updated", "turn/interrupted"]
    assert session.events[-3].payload["ok"] is True
    assert session.active_turn_id is None


async def test_interrupt_without_active_turn_returns_none(workspace):
    store, session, engine = _engine(workspace, ScriptProvider([]))
    assert engine.interrupt(session.id) is None
