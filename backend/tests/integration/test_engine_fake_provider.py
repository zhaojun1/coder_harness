"""F-55 主循环：步骤、工具调用、拦截、闸门与失败（假 provider + 假执行世界）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import load_config
from app.engine.loop import Engine, TurnInProgress
from app.provider.base import (
    ProviderError,
    ProviderResponse,
    StreamChunk,
    ToolCall,
    Usage,
)
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.store.memory import Session, SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class FakeWorld:
    """宿主机文件系统上的假执行世界：读写直接落盘，run 只回空结果。"""

    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        return ExecResult(
            exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False
        )

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class FakeSandbox:
    def __init__(self) -> None:
        self._world = FakeWorld()

    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return self._world


class FailingProvider:
    async def complete(self, **kwargs) -> ProviderResponse:
        raise ProviderError("AUTH_FAILED", "密钥无效", recoverable=False)


class StreamingProvider:
    """带 `stream()` 的假 provider：验证引擎按分片落 `assistant/text_delta`。"""

    def __init__(self, parts: list[str]) -> None:
        self._parts = parts

    async def complete(self, **kwargs) -> ProviderResponse:
        raise AssertionError("引擎应走 stream()")

    async def stream(self, **kwargs):
        for part in self._parts:
            yield StreamChunk(type="text_delta", text=part)
        yield StreamChunk(
            type="done",
            response=ProviderResponse(content="".join(self._parts), model="fake"),
        )


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    (path / "a.txt").write_text("第一行\n第二行\n", encoding="utf-8")
    return path


def _engine(workspace, provider, environ=None):
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(),
        provider=provider,
        config=load_config(environ=environ or {}, secret_file=None),
    )
    return store, session, engine


def _types(session: Session) -> list[str]:
    return [event.type for event in session.events]


def _tool_call(name: str, args: dict, call_id: str = "c1", **kwargs) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
        **kwargs,
    )


async def _run(engine: Engine, session: Session, content: str = "看看 a.txt") -> str:
    turn_id, _ = engine.begin_turn(session.id, content)
    await engine.run_turn(session.id, turn_id)
    return turn_id


async def test_turn_without_tools_ends_normally(workspace):
    store, session, engine = _engine(
        workspace, ScriptedProvider([ProviderResponse(content="回答", model="fake")])
    )
    turn_id, user_seq = engine.begin_turn(session.id, "你好")
    await engine.run_turn(session.id, turn_id)

    assert _types(session) == [
        "session/created",
        "user/message",
        "turn/started",
        "assistant/message",
        "audit/recorded",
        "budget/updated",
        "turn/finished",
    ]
    assert [event.seq for event in session.events] == [1, 2, 3, 4, 5, 6, 7]
    assert session.events[1].payload["turn_id"] == turn_id
    assert session.events[2].payload["user_seq"] == user_seq
    assert session.events[3].payload["content"] == "回答"
    assert session.events[6].payload == {
        "turn_id": turn_id,
        "steps": 1,
        "stop_reason": "end_turn",
    }
    assert session.active_turn_id is None


async def test_tool_call_runs_and_result_goes_back_to_model(workspace):
    seen: dict = {}

    def second(messages):
        seen["messages"] = messages
        return ProviderResponse(content="读完了", model="fake")

    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                _tool_call(
                    "read_file",
                    {"path": "a.txt"},
                    usage=Usage(input_tokens=10, output_tokens=5),
                ),
                second,
            ]
        ),
    )
    await _run(engine, session)

    assert _types(session) == [
        "session/created",
        "user/message",
        "turn/started",
        "assistant/message",
        "audit/recorded",
        "tool/call_requested",
        "tool/call_started",
        "tool/call_finished",
        "assistant/message",
        "audit/recorded",
        "budget/updated",
        "turn/finished",
    ]
    requested = session.events[5].payload
    assert requested["name"] == "read_file"
    assert requested["risk"] == "readonly"
    assert requested["step"] == 1
    finished = session.events[7].payload
    assert finished["ok"] is True
    assert finished["tool_call_id"] == "c1"
    assert "第一行" in session.tool_outputs["c1"]

    tool_message = next(item for item in seen["messages"] if item["role"] == "tool")
    assert tool_message["tool_call_id"] == "c1"
    assert "第一行" in tool_message["content"]
    assert session.events[-1].payload["steps"] == 2


async def test_blocked_path_emits_blocked_and_turn_continues(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                _tool_call("read_file", {"path": "../../etc/passwd"}),
                ProviderResponse(content="换个办法", model="fake"),
            ]
        ),
    )
    await _run(engine, session)

    blocked = next(event for event in session.events if event.type == "tool/call_blocked")
    assert blocked.payload["blocker"] == "path"
    assert "PATH_OUTSIDE_WORKDIR" in blocked.payload["reason"]
    # 工具被拦不终止轮次，模型还有机会改方案
    assert session.events[-1].type == "turn/finished"


async def test_unknown_tool_is_a_failure_not_a_block(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                _tool_call("nope", {}),
                ProviderResponse(content="好的", model="fake"),
            ]
        ),
    )
    await _run(engine, session)

    finished = next(event for event in session.events if event.type == "tool/call_finished")
    assert finished.payload["ok"] is False
    assert "未知工具" in session.tool_outputs["c1"]
    assert not any(event.type == "tool/call_blocked" for event in session.events)


async def test_missing_file_is_reported_as_tool_failure(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                _tool_call("read_file", {"path": "不存在.txt"}),
                ProviderResponse(content="知道了", model="fake"),
            ]
        ),
    )
    await _run(engine, session)

    finished = next(event for event in session.events if event.type == "tool/call_finished")
    assert finished.payload["ok"] is False
    assert finished.payload["error_code"] is None
    assert "文件不存在" in session.tool_outputs["c1"]


async def test_max_steps_gate_stops_turn(workspace):
    call = _tool_call("read_file", {"path": "a.txt"})
    store, session, engine = _engine(
        workspace,
        ScriptedProvider([call, call, call]),
        environ={"WCA_ENGINE_MAX_STEPS_PER_TURN": "2"},
    )
    turn_id = await _run(engine, session)

    assert session.events[-1].payload == {
        "turn_id": turn_id,
        "steps": 2,
        "stop_reason": "max_steps",
    }
    assert session.active_turn_id is None


async def test_budget_gate_stops_turn(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                _tool_call(
                    "read_file",
                    {"path": "a.txt"},
                    usage=Usage(input_tokens=8, output_tokens=5),
                ),
                ProviderResponse(content="用不上了", model="fake"),
            ]
        ),
        environ={"WCA_ENGINE_MAX_TOKENS_PER_TURN": "10"},
    )
    turn_id = await _run(engine, session)

    assert session.events[-1].payload == {
        "turn_id": turn_id,
        "steps": 1,
        "stop_reason": "budget",
    }


async def test_provider_error_fails_turn(workspace):
    store, session, engine = _engine(workspace, FailingProvider())
    turn_id, _ = engine.begin_turn(session.id, "你好")
    await engine.run_turn(session.id, turn_id)

    assert _types(session)[-2:] == ["error/raised", "turn/failed"]
    assert session.events[-1].payload["error_code"] == "AUTH_FAILED"
    assert session.events[-1].payload["recoverable"] is False
    assert session.active_turn_id is None


async def test_second_turn_is_rejected_while_one_is_running(workspace):
    store, session, engine = _engine(
        workspace, ScriptedProvider([ProviderResponse(content="ok", model="fake")])
    )
    engine.begin_turn(session.id, "第一条")
    with pytest.raises(TurnInProgress):
        engine.begin_turn(session.id, "第二条")


async def test_read_before_edit_holds_across_steps(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                _tool_call("read_file", {"path": "a.txt"}),
                _tool_call(
                    "edit_file",
                    {"path": "a.txt", "old_string": "第一行", "new_string": "改过了"},
                    call_id="c2",
                ),
                ProviderResponse(content="改完了", model="fake"),
            ]
        ),
    )
    await _run(engine, session)

    assert "改过了" in (workspace / "a.txt").read_text(encoding="utf-8")
    assert session.events[-1].type == "turn/finished"


async def test_edit_without_read_is_refused(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                _tool_call(
                    "edit_file",
                    {"path": "a.txt", "old_string": "第一行", "new_string": "改过了"},
                ),
                ProviderResponse(content="先读再改", model="fake"),
            ]
        ),
    )
    await _run(engine, session)

    finished = next(event for event in session.events if event.type == "tool/call_finished")
    assert finished.payload["ok"] is False
    assert (workspace / "a.txt").read_text(encoding="utf-8").startswith("第一行")


async def test_streaming_emits_text_delta_before_assistant_message(workspace):
    """F-05：分片先落增量事件，定稿再落 `assistant/message`，两者内容一致。"""
    parts = ["一二三四五六七八九十", "甲乙丙丁戊己庚辛壬癸", "子丑寅卯辰巳午未申酉"]
    store, session, engine = _engine(workspace, StreamingProvider(parts))
    await _run(engine, session, "你好")

    types = _types(session)
    assert types.index("assistant/text_delta") < types.index("assistant/message")
    deltas = [event for event in session.events if event.type == "assistant/text_delta"]
    # 相邻分片按 DELTA_FLUSH_CHARS 合并，事件数少于分片数
    assert len(deltas) == 2
    assert "".join(event.payload["delta"] for event in deltas) == "".join(parts)
    assert {event.payload["step"] for event in deltas} == {1}
    finished = [e for e in session.events if e.type == "assistant/message"][-1]
    assert finished.payload["content"] == "".join(parts)


async def test_max_tokens_response_fails_instead_of_ending_normally(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [
                ProviderResponse(
                    content="",
                    model="fake",
                    finish_reason="max_tokens",
                    usage=Usage(input_tokens=32749, output_tokens=17),
                )
            ]
        ),
    )
    await _run(engine, session)

    failed = [e for e in session.events if e.type == "turn/failed"]
    assert len(failed) == 1
    assert failed[0].payload["error_code"] == "PROVIDER_OUTPUT_TRUNCATED"
    assert failed[0].payload["recoverable"] is True
    assert not any(e.type == "turn/finished" for e in session.events)
    assert session.active_turn_id is None


async def test_empty_response_fails_instead_of_ending_normally(workspace):
    store, session, engine = _engine(
        workspace,
        ScriptedProvider(
            [ProviderResponse(content="", model="fake", finish_reason="end_turn")]
        ),
    )
    await _run(engine, session)

    failed = [e for e in session.events if e.type == "turn/failed"]
    assert len(failed) == 1
    assert failed[0].payload["error_code"] == "PROVIDER_EMPTY_RESPONSE"
    assert not any(e.type == "turn/finished" for e in session.events)


async def test_model_request_uses_output_cap_not_turn_budget(workspace):
    provider = ScriptedProvider([ProviderResponse(content="ok", model="fake")])
    store, session, engine = _engine(
        workspace, provider, environ={"WCA_PROVIDER_MAX_OUTPUT_TOKENS": "1024"}
    )
    await _run(engine, session)

    assert provider.calls[0]["max_tokens"] == 1024
