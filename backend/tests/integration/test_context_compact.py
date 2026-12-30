"""F-29 compact 工具接入引擎：模型主动触发摘要并保留最近步。"""

from __future__ import annotations

import json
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

SUMMARY = """## 任务目标
读取 a.txt 并总结
## 已确认结论
a.txt 存在且可读
## 已改文件与关键位置
无
## 工作区状态
工作区干净
## 未解决问题
无
## 下一步动作
给出总结"""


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


def _config():
    return load_config(
        environ={
            "WCA_CONTEXT_SUMMARIZE_WINDOW_TOKENS": "1000000",
            "WCA_CONTEXT_SUMMARIZE_KEEP_RECENT_STEPS": "1",
        },
        secret_file=None,
    )


def _call(call_id: str, name: str, args: dict) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
    )


async def test_compact_tool_triggers_tool_summary_and_continues(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    (workdir / "a.txt").write_text("hello\n", encoding="utf-8")
    provider = ScriptedProvider(
        [
            _call("c1", "read_file", {"path": "a.txt"}),
            _call("c2", "compact", {"reason": "定位完问题"}),
            ProviderResponse(content=SUMMARY, model="fake"),
            ProviderResponse(content="完成", model="fake"),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=_config(),
    )
    turn_id, _ = engine.begin_turn(session.id, "读取 a.txt")
    await engine.run_turn(session.id, turn_id)

    summarized = [e for e in session.events if e.type == "context/summarized"]
    assert len(summarized) == 1
    assert summarized[0].payload["trigger"] == "tool"
    assert summarized[0].payload["self_check_passed"] is True
    assert summarized[0].payload["summary"] == SUMMARY

    finished = [
        e for e in session.events
        if e.type == "tool/call_finished" and e.payload["tool_call_id"] == "c2"
    ]
    assert len(finished) == 1
    assert finished[0].payload["ok"] is True
    assert "已压缩上下文" in finished[0].payload["output_summary"]

    summary_calls = [call for call in provider.calls if call["tools"] == []]
    assert len(summary_calls) == 1
    main_messages = provider.calls[-1]["messages"]
    assert "此前上下文摘要" in main_messages[1]["content"]


async def test_compact_without_old_context_returns_failure(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    provider = ScriptedProvider(
        [
            _call("c1", "compact", {"reason": "刚开始"}),
            ProviderResponse(content="完成", model="fake"),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=_config(),
    )
    turn_id, _ = engine.begin_turn(session.id, "开始")
    await engine.run_turn(session.id, turn_id)

    assert not [e for e in session.events if e.type == "context/summarized"]
    finished = [
        e for e in session.events
        if e.type == "tool/call_finished" and e.payload["tool_call_id"] == "c1"
    ]
    assert finished[0].payload["ok"] is False
    assert "未执行压缩" in finished[0].payload["output_summary"]
    assert [e for e in session.events if e.type == "turn/finished"][-1].payload["stop_reason"] == "end_turn"
