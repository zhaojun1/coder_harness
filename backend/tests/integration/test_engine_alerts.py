"""F-40 告警：预算预警 / 超限自动停、token 闸门与沙箱异常事件。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall, Usage
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult, SandboxError
from app.store.memory import Session, SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class AlertWorld:
    """可控的假执行世界：返回固定结果或抛沙箱异常。"""

    def __init__(
        self,
        *,
        result: ExecResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self._result = result
        self._error = error

    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return ExecResult(
            exit_code=0, stdout="ok", stderr="", duration_ms=1, truncated=False
        )

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class AlertSandbox:
    def __init__(self, world: AlertWorld) -> None:
        self._world = world

    def world(self, session_id: str, host_workdir: str) -> AlertWorld:
        return self._world


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    (path / "a.txt").write_text("第一行\n", encoding="utf-8")
    return path


def _engine(workspace, provider, *, world=None, environ=None):
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=AlertSandbox(world or AlertWorld()),
        provider=provider,
        config=load_config(environ=environ or {}, secret_file=None),
    )
    return store, session, engine


def _tool_call(name: str, args: dict, call_id: str = "c1", **kwargs) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
        **kwargs,
    )


async def _run(engine: Engine, session: Session, content: str = "干活") -> str:
    turn_id, _ = engine.begin_turn(session.id, content)
    await engine.run_turn(session.id, turn_id)
    return turn_id


def _of_type(session: Session, event_type: str) -> list:
    return [event for event in session.events if event.type == event_type]


async def test_budget_warns_then_stops_turn(workspace):
    provider = ScriptedProvider(
        [
            _tool_call(
                "read_file",
                {"path": "a.txt"},
                usage=Usage(input_tokens=9000, output_tokens=0),
            ),
            ProviderResponse(
                content="完成",
                model="fake",
                usage=Usage(input_tokens=1000, output_tokens=0),
            ),
        ]
    )
    store, session, engine = _engine(
        workspace,
        provider,
        environ={
            "WCA_PROVIDER_PRICE_INPUT_USD_PER_1M": "1",
            "WCA_BUDGET_SESSION_USD": "0.01",
        },
    )
    turn_id = await _run(engine, session)

    # 首步 $0.009（≥ 0.8×0.01）预警一次；第二步再花 $0.001 触及上限自动停
    exceeded = _of_type(session, "budget/exceeded")
    assert [event.payload for event in exceeded] == [
        {"limit": 0.01, "actual": 0.009, "action": "warn", "unit": "usd"},
        {"limit": 0.01, "actual": 0.01, "action": "stop", "unit": "usd"},
    ]
    types = [event.type for event in session.events]
    assert types.index("budget/exceeded") < types.index("tool/call_requested")
    assert types.index("budget/updated") < types.index("turn/finished")
    assert session.events[-1].payload == {
        "turn_id": turn_id,
        "steps": 2,
        "stop_reason": "budget",
    }
    assert len(provider.calls) == 2
    assert session.active_turn_id is None


async def test_budget_stop_prevents_next_turn_request(workspace):
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="烧超了",
                model="fake",
                usage=Usage(input_tokens=20000, output_tokens=0),
            )
        ]
    )
    store, session, engine = _engine(
        workspace,
        provider,
        environ={
            "WCA_PROVIDER_PRICE_INPUT_USD_PER_1M": "1",
            "WCA_BUDGET_SESSION_USD": "0.01",
        },
    )
    await _run(engine, session)

    stop = _of_type(session, "budget/exceeded")
    assert stop[-1].payload["action"] == "stop"
    assert stop[-1].payload["actual"] == 0.02
    assert session.events[-1].payload["stop_reason"] == "budget"
    assert len(provider.calls) == 1

    # 会话已超限：下一轮直接结束，不再请求模型
    second_turn = await _run(engine, session, "继续")
    assert len(provider.calls) == 1
    assert session.events[-1].payload == {
        "turn_id": second_turn,
        "steps": 0,
        "stop_reason": "budget",
    }
    assert _of_type(session, "budget/exceeded")[-1].payload["action"] == "stop"
    assert session.active_turn_id is None


async def test_token_gate_emits_budget_exceeded(workspace):
    provider = ScriptedProvider(
        [
            _tool_call(
                "read_file",
                {"path": "a.txt"},
                usage=Usage(input_tokens=8, output_tokens=5),
            ),
            ProviderResponse(content="用不上了", model="fake"),
        ]
    )
    store, session, engine = _engine(
        workspace, provider, environ={"WCA_ENGINE_MAX_TOKENS_PER_TURN": "10"}
    )
    await _run(engine, session)

    exceeded = _of_type(session, "budget/exceeded")
    assert [event.payload for event in exceeded] == [
        {"limit": 10, "actual": 13, "action": "stop", "unit": "tokens"}
    ]
    assert session.events[-1].payload["stop_reason"] == "budget"


async def test_sandbox_errors_emit_events(workspace):
    # 容器启动失败 → sandbox/error(container_start) + 拦截
    provider = ScriptedProvider(
        [
            _tool_call("bash", {"command": "echo hi"}),
            ProviderResponse(content="换个办法", model="fake"),
        ]
    )
    _, failed, engine = _engine(
        workspace,
        provider,
        world=AlertWorld(error=SandboxError("沙箱容器启动失败：no docker")),
    )
    await _run(engine, failed)
    sandbox_error = _of_type(failed, "sandbox/error")
    assert len(sandbox_error) == 1
    assert sandbox_error[0].payload["kind"] == "container_start"
    assert "容器启动失败" in sandbox_error[0].payload["message"]
    blocked = _of_type(failed, "tool/call_blocked")
    assert blocked[0].payload["blocker"] == "sandbox"
    assert failed.events[-1].type == "turn/finished"

    # 命令超时 → sandbox/error(timeout)，轮次继续
    timeout_world = AlertWorld(
        result=ExecResult(
            exit_code=-1,
            stdout="",
            stderr="",
            duration_ms=120000,
            truncated=False,
            killed_reason="timeout",
        )
    )
    provider2 = ScriptedProvider(
        [
            _tool_call("bash", {"command": "echo hi", "timeout_s": 1}),
            ProviderResponse(content="超时了", model="fake"),
        ]
    )
    _, timed_out, engine2 = _engine(workspace, provider2, world=timeout_world)
    await _run(engine2, timed_out)
    sandbox_error2 = _of_type(timed_out, "sandbox/error")
    assert len(sandbox_error2) == 1
    assert sandbox_error2[0].payload["kind"] == "timeout"
    assert "命令超时" in sandbox_error2[0].payload["message"]
    finished = _of_type(timed_out, "tool/call_finished")
    assert finished[0].payload["ok"] is False
    assert timed_out.events[-1].type == "turn/finished"
