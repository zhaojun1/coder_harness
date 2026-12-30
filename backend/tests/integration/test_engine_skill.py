"""F-30 read_skill 接入引擎：正文按需进上下文，加载事件与会话上限可还原。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import load_config
from app.context.skills import Skill, SkillLibrary
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration

BODY = "# TDD\n先写一个失败的测试，再做最小实现，最后重构。\nSECRET_SKILL_BODY_MARKER"
LIBRARY = SkillLibrary(
    [
        Skill("tdd", "测试驱动开发流程", BODY),
        Skill("review", "代码审查流程", "# Review\n检查边界条件"),
    ]
)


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


def _call(call_id: str, name: str, args: dict) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
    )


async def test_skill_index_in_system_prompt_and_body_only_after_read(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    provider = ScriptedProvider(
        [
            _call("c1", "read_skill", {"name": "tdd"}),
            ProviderResponse(content="完成", model="fake"),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(LIBRARY),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
        skills=LIBRARY,
    )
    turn_id, _ = engine.begin_turn(session.id, "按技能做")
    await engine.run_turn(session.id, turn_id)

    first_system = provider.calls[0]["messages"][0]["content"]
    assert "- tdd：测试驱动开发流程" in first_system
    assert "- review：代码审查流程" in first_system
    assert "SECRET_SKILL_BODY_MARKER" not in first_system

    tool_message = next(
        message
        for message in provider.calls[1]["messages"]
        if message.get("role") == "tool"
    )
    assert "SECRET_SKILL_BODY_MARKER" in tool_message["content"]

    loaded = [e for e in session.events if e.type == "context/skill_loaded"]
    assert len(loaded) == 1
    assert loaded[0].payload["skill"] == "tdd"
    assert loaded[0].payload["tokens"] > 0
    assert loaded[0].payload["turn_id"] == turn_id
    assert loaded[0].payload["step"] == 1


async def test_repeated_load_no_duplicate_event_and_max_loaded_enforced(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    provider = ScriptedProvider(
        [
            _call("c1", "read_skill", {"name": "tdd"}),
            _call("c2", "read_skill", {"name": "tdd"}),
            _call("c3", "read_skill", {"name": "review"}),
            ProviderResponse(content="完成", model="fake"),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(LIBRARY, max_loaded=1),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
        skills=LIBRARY,
    )
    turn_id, _ = engine.begin_turn(session.id, "按技能做")
    await engine.run_turn(session.id, turn_id)

    loaded = [e for e in session.events if e.type == "context/skill_loaded"]
    assert len(loaded) == 1
    finished = {
        e.payload["tool_call_id"]: e.payload
        for e in session.events
        if e.type == "tool/call_finished"
    }
    assert finished["c1"]["ok"] is True
    assert finished["c2"]["ok"] is True
    assert finished["c3"]["ok"] is False
    assert "上限" in finished["c3"]["output_summary"]
