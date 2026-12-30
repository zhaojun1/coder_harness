"""F-31 todo_write 接入引擎：落 todo/updated 事件并进入下一请求的动态后缀。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class FakeWorld:
    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False)

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class FakeSandbox:
    def __init__(self, world: FakeWorld) -> None:
        self._world = world

    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return self._world


def _todo_call(call_id: str, items: list[dict]) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(
            ToolCall(id=call_id, name="todo_write", args={"items": items}),
        ),
        model="fake",
        finish_reason="tool_use",
    )


async def test_todo_events_and_dynamic_suffix(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    captured: list[dict] = []

    def final(messages):
        captured.append(messages[0]["content"])
        return ProviderResponse(content="完成", model="fake")

    provider = ScriptedProvider(
        [
            _todo_call(
                "c1",
                [
                    {"id": "1", "content": "读代码", "status": "pending"},
                    {"id": "2", "content": "写测试", "status": "pending"},
                ],
            ),
            _todo_call(
                "c2",
                [
                    {"id": "1", "content": "读代码", "status": "completed"},
                    {"id": "2", "content": "写测试", "status": "in_progress"},
                ],
            ),
            final,
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
    )
    turn_id, _ = engine.begin_turn(session.id, "开始任务")
    await engine.run_turn(session.id, turn_id)

    todo_events = [e for e in session.events if e.type == "todo/updated"]
    assert len(todo_events) == 2
    # 全量覆盖：第二次事件是完整的新清单
    assert todo_events[1].payload["items"] == [
        {"id": "1", "content": "读代码", "status": "completed"},
        {"id": "2", "content": "写测试", "status": "in_progress"},
    ]
    assert todo_events[1].payload["turn_id"] == turn_id

    types = [e.type for e in session.events]
    assert types.index("todo/updated") < types.index("turn/finished")
    # 下一次模型请求的动态后缀里能看到最新清单
    assert len(captured) == 1
    system = captured[0]
    assert "任务清单" in system
    assert "[completed] 1：读代码" in system
    assert "[in_progress] 2：写测试" in system
    assert "[pending] 1：读代码" not in system
    assert session.events[-1].type == "turn/finished"
