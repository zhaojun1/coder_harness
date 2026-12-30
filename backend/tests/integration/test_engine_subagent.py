"""F-62 subagent 引擎集成：只读隔离子循环、结果摘要回主上下文、步骤只记 span。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall, Usage
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.store.audit import SqliteAuditStore
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class FakeWorld:
    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        # 子代理 grep 用的假 ripgrep 输出
        return ExecResult(
            exit_code=0,
            stdout="a.txt:1:needle here\n",
            stderr="",
            duration_ms=1,
            truncated=False,
        )

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class FakeSandbox:
    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return FakeWorld()


def _call(name: str, args: dict[str, Any], call_id: str) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
        usage=Usage(input_tokens=10, output_tokens=5),
    )


async def test_subagent_probes_readonly_without_polluting_main_context(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("needle here\n", encoding="utf-8")
    provider = ScriptedProvider(
        [
            _call("subagent", {"task": "在仓库找 needle", "max_steps": 3}, "s1"),
            _call("grep", {"pattern": "needle"}, "g1"),
            ProviderResponse(content="找到 needle 在 a.txt:1", model="fake"),
            ProviderResponse(content="结论：a.txt 第 1 行有 needle", model="fake"),
        ]
    )
    audit = SqliteAuditStore(tmp_path / "audit.db")
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
        audit=audit,
    )
    turn_id, _ = engine.begin_turn(session.id, "找一下 needle")
    await engine.run_turn(session.id, turn_id)

    # 主事件日志里只有 subagent 这次工具调用，没有子代理内部的 grep / 模型步骤
    requested = [e for e in session.events if e.type == "tool/call_requested"]
    assert [e.payload["name"] for e in requested] == ["subagent"]
    assistant = [e for e in session.events if e.type == "assistant/message"]
    assert [e.payload["content"] for e in assistant] == [
        "",
        "结论：a.txt 第 1 行有 needle",
    ]
    sub_finished = [
        e
        for e in session.events
        if e.type == "tool/call_finished" and e.payload["tool_call_id"] == "s1"
    ]
    assert len(sub_finished) == 1
    assert sub_finished[0].payload["ok"] is True
    assert "找到 needle 在 a.txt:1" in sub_finished[0].payload["output_summary"]
    assert session.events[-1].payload["stop_reason"] == "end_turn"

    # 子代理能看到的工具只有只读子集
    subagent_call = provider.calls[1]
    sub_tool_names = {tool["function"]["name"] for tool in subagent_call["tools"]}
    assert {"read_file", "grep", "glob"} <= sub_tool_names
    assert not ({"bash", "write_file", "edit_file", "subagent", "compact", "todo_write"} & sub_tool_names)

    # 子代理调用记入成本账本与外发审计（不往主事件日志落事件）
    assert len(store.list_costs(session.id)) >= 2
    outbound = audit.list(session_id=session.id, category="outbound")
    assert any(item.action == "subagent" for item in outbound)
    assert not [e for e in session.events if e.type == "audit/recorded" and e.payload.get("action") == "subagent"]

    # trace span：子代理步骤与只读工具调用都有记录
    spans = store.list_spans(session.id, turn_id)
    by_name = {span.name: span for span in spans}
    assert "subagent" in by_name
    assert "subagent.step.1" in by_name
    assert "subagent.step.2" in by_name
    assert "subagent.tool.grep" in by_name
    assert by_name["subagent.step.1"].parent_id == by_name["subagent"].span_id
    assert by_name["subagent.tool.grep"].parent_id == by_name["subagent.step.1"].span_id
    assert by_name["subagent"].attrs["ok"] is True
    assert by_name["subagent"].attrs["steps"] == 2


async def test_subagent_cannot_call_write_tools(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = ScriptedProvider(
        [
            _call("subagent", {"task": "写文件", "max_steps": 2}, "s1"),
            _call("write_file", {"path": "new.txt", "content": "x"}, "w1"),
            ProviderResponse(content="无法写入，只能只读探查", model="fake"),
            ProviderResponse(content="子代理无法写入", model="fake"),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
    )
    turn_id, _ = engine.begin_turn(session.id, "让子代理写文件")
    await engine.run_turn(session.id, turn_id)

    assert not (workspace / "new.txt").exists()
    assert [e.payload["name"] for e in session.events if e.type == "tool/call_requested"] == ["subagent"]
    spans = {span.name: span for span in store.list_spans(session.id, turn_id)}
    assert spans["subagent.tool.write_file"].attrs["ok"] is False
    assert spans["subagent"].attrs["ok"] is True
    assert session.events[-1].payload["stop_reason"] == "end_turn"
