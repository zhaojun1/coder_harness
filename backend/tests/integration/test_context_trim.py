"""F-26 规则裁剪接入引擎：超长工具输出被截断、重复读取被去重并落 context/trimmed。"""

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


async def test_engine_trims_large_and_duplicate_tool_outputs(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    (workdir / "big.txt").write_text(
        "\n".join(f"line {i}" for i in range(1, 21)) + "\n", encoding="utf-8"
    )
    seen_requests: list[list[dict]] = []

    def capture(messages):
        seen_requests.append(messages)
        return ProviderResponse(content="done", model="fake")

    call = ToolCall(
        id="r1", name="read_file", args={"path": "big.txt"}
    )
    second_call = ToolCall(
        id="r2", name="read_file", args={"path": "big.txt"}
    )
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="", tool_calls=(call,), model="fake", finish_reason="tool_use"
            ),
            ProviderResponse(
                content="",
                tool_calls=(second_call,),
                model="fake",
                finish_reason="tool_use",
            ),
            capture,
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    config = load_config(
        environ={
            "WCA_CONTEXT_TRIM_HEAD_LINES": "3",
            "WCA_CONTEXT_TRIM_TAIL_LINES": "2",
        },
        secret_file=None,
    )
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=config,
    )
    turn_id, _ = engine.begin_turn(session.id, "读文件")
    await engine.run_turn(session.id, turn_id)

    events = [event for event in session.events if event.type == "context/trimmed"]
    assert events, "应当落 context/trimmed 事件"
    strategies = {event.payload["strategy"] for event in events}
    assert any("truncate" in item for item in strategies)
    assert any("dedup" in item for item in strategies)
    for event in events:
        assert event.payload["after_tokens"] <= event.payload["before_tokens"]
        assert event.payload["dropped_items"] >= 1
        assert event.payload["turn_id"] == turn_id

    # 第三次请求（最终回答前）模型看到的是裁剪后的输出：首条被截断，第二条去重
    final_messages = seen_requests[-1]
    tool_messages = [m for m in final_messages if m.get("role") == "tool"]
    assert len(tool_messages) == 2
    first_content = tool_messages[0]["content"]
    assert "lines omitted" in first_content
    assert "line 20" in first_content
    assert tool_messages[1]["content"] == "已读取，未变化（见步骤 1）"

    # 事实源不被裁剪：tool_outputs 仍保留全文
    full = session.tool_outputs["r1"]
    assert "line 10" in full
    assert "lines omitted" not in full
    # 轮次正常结束
    assert session.events[-1].type == "turn/finished"


async def test_persistent_loop_stops_turn_with_failure(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    (workdir / "big.txt").write_text("hello\n", encoding="utf-8")

    def repeat_call(_messages):
        return ProviderResponse(
            content="",
            tool_calls=(ToolCall(id="r1", name="read_file", args={"path": "big.txt"}),),
            model="fake",
            finish_reason="tool_use",
        )

    provider = ScriptedProvider([repeat_call] * 10)
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    config = load_config(
        environ={
            "WCA_CONTEXT_LOOP_DETECT_THRESHOLD": "2",
            "WCA_CONTEXT_LOOP_DETECT_STOP_AFTER": "2",
        },
        secret_file=None,
    )
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=config,
    )
    turn_id, _ = engine.begin_turn(session.id, "读文件")
    await engine.run_turn(session.id, turn_id)

    assert len(provider.calls) == 3
    failed = [e for e in session.events if e.type == "turn/failed"]
    assert len(failed) == 1
    assert failed[0].payload["error_code"] == "LOOP_DETECTED"
    assert any(
        e.type == "context/trimmed" and "loop" in e.payload["strategy"]
        for e in session.events
    )
    assert session.active_turn_id is None
