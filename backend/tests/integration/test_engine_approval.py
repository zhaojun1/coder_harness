"""F-17 / F-18 审批：高危命令挂起、放行、拒绝理由回模型、超时与 API 权威。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.safety import ApprovalManager
from app.sandbox import ExecResult
from app.server.app import create_app
from app.store.audit import SqliteAuditStore
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class FakeWorld:
    def __init__(self) -> None:
        self.runs: list[str] = []

    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        self.runs.append(cmd)
        return ExecResult(exit_code=0, stdout="done", stderr="", duration_ms=1, truncated=False)

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class FakeSandbox:
    def __init__(self, world: FakeWorld) -> None:
        self._world = world

    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return self._world


def _bash_call(command: str = "rm -rf build", call_id: str = "c1") -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name="bash", args={"command": command}),),
        model="fake",
        finish_reason="tool_use",
    )


async def _wait_pending(store, session_id: str) -> None:
    for _ in range(200):
        if store.list_approvals(session_id, "pending"):
            return
        await asyncio.sleep(0)
    raise AssertionError("审批单没有挂起")


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def _engine(workspace, provider, *, environ=None):
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    world = FakeWorld()
    approvals = ApprovalManager(store)
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(world),
        provider=provider,
        config=load_config(environ=environ or {}, secret_file=None),
        approvals=approvals,
    )
    return store, session, engine, approvals, world


async def test_interrupt_while_waiting_approval_expires_pending(workspace):
    provider = ScriptedProvider([_bash_call()])
    store, session, engine, approvals, world = _engine(workspace, provider)
    turn_id, _ = engine.begin_turn(session.id, "清理构建目录")
    task = asyncio.create_task(engine.run_turn(session.id, turn_id))
    await _wait_pending(store, session.id)

    engine.interrupt(session.id)
    await task

    assert approvals.list(session.id, "pending") == []
    expired = approvals.list(session.id, "expired")
    assert len(expired) == 1
    assert world.runs == []
    types = [event.type for event in session.events]
    assert "approval/expired" in types
    assert types[-1] == "turn/interrupted"


async def test_high_risk_command_suspends_then_runs_when_approved(workspace):
    provider = ScriptedProvider(
        [_bash_call(), ProviderResponse(content="删完了", model="fake")]
    )
    store, session, engine, approvals, world = _engine(workspace, provider)
    turn_id, _ = engine.begin_turn(session.id, "清理构建目录")
    task = asyncio.create_task(engine.run_turn(session.id, turn_id))

    await _wait_pending(store, session.id)
    assert not task.done()
    assert world.runs == []

    approval = approvals.list(session.id, "pending")[0]
    approvals.decide(session.id, approval.id, decision="approve", scope="once")
    await task

    assert world.runs == ["rm -rf build"]
    types = [event.type for event in session.events]
    assert types.index("approval/requested") < types.index("approval/decided")
    assert types.index("approval/decided") < types.index("tool/call_started")
    assert types[-1] == "turn/finished"
    requested = next(e for e in session.events if e.type == "approval/requested")
    assert requested.payload["target"] == "rm -rf build"
    assert requested.payload["kind"] == "command"
    assert any(e.type == "audit/recorded" and e.payload["category"] == "approval" for e in session.events)


async def test_rejected_approval_returns_reason_to_model_and_continues(workspace):
    seen: list[dict] = []

    def second(messages):
        seen.extend(messages)
        return ProviderResponse(content="好，我改用别的方式", model="fake")

    provider = ScriptedProvider([_bash_call(), second])
    store, session, engine, approvals, world = _engine(workspace, provider)
    turn_id, _ = engine.begin_turn(session.id, "清理目录")
    task = asyncio.create_task(engine.run_turn(session.id, turn_id))
    await _wait_pending(store, session.id)
    approval = approvals.list(session.id, "pending")[0]
    approvals.decide(
        session.id, approval.id, decision="reject", note="构建目录还要用"
    )
    await task

    assert world.runs == []
    blocked = next(e for e in session.events if e.type == "tool/call_blocked")
    assert blocked.payload["blocker"] == "approval"
    assert "构建目录还要用" in blocked.payload["reason"]
    tool_message = next(item for item in seen if item["role"] == "tool")
    assert "构建目录还要用" in tool_message["content"]
    assert session.events[-1].type == "turn/finished"


async def test_approval_timeout_is_treated_as_rejection(workspace):
    provider = ScriptedProvider(
        [_bash_call(), ProviderResponse(content="超时就先不做", model="fake")]
    )
    store, session, engine, _, world = _engine(
        workspace,
        provider,
        environ={"WCA_SAFETY_APPROVAL_TIMEOUT_S": "0"},
    )
    await _run(engine, session)

    assert world.runs == []
    types = [event.type for event in session.events]
    assert "approval/expired" in types
    blocked = next(e for e in session.events if e.type == "tool/call_blocked")
    assert blocked.payload["blocker"] == "approval"
    assert "超时" in blocked.payload["reason"]


async def _run(engine, session):
    turn_id, _ = engine.begin_turn(session.id, "清理目录")
    await engine.run_turn(session.id, turn_id)


@pytest.fixture()
def make_client(tmp_path):
    def factory(provider=None, *, environ=None):
        config = load_config(
            environ={
                "WCA_WORKSPACE_ALLOWED_ROOTS": "[\"" + str(tmp_path) + "\"]",
                "WCA_LOG_DIR": str(tmp_path / "logs"),
                "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
                "WCA_STORE_AUDIT_DB": str(tmp_path / "audit.db"),
                **(environ or {}),
            },
            secret_file=None,
        )
        app = create_app(
            config,
            provider=provider,
            audit_store=SqliteAuditStore(tmp_path / "audit.db"),
        )
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        return client, app

    return factory


async def _drain(app) -> None:
    while app.state.turn_tasks:
        await asyncio.gather(*list(app.state.turn_tasks))


async def _wait_api_pending(client, session_id: str) -> dict:
    for _ in range(200):
        items = (
            await client.get(f"/api/sessions/{session_id}/approvals?status=pending")
        ).json()["items"]
        if items:
            return items[0]
        await asyncio.sleep(0)
    raise AssertionError("审批单没有挂起")


async def test_api_reject_wakes_engine_and_duplicate_is_conflict(make_client, workspace):
    seen: list[dict] = []

    def second(messages):
        seen.extend(messages)
        return ProviderResponse(content="收到拒绝理由，换方案", model="fake")

    client, app = make_client(ScriptedProvider([_bash_call(), second]))
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "删 build"}
        )
        approval = await _wait_api_pending(client, session_id)
        assert approval["target"] == "rm -rf build"
        assert approval["risk"] == "high_risk"

        missing_scope = await client.post(
            f"/api/sessions/{session_id}/approvals/{approval['approval_id']}",
            json={"decision": "approve"},
        )
        assert missing_scope.status_code == 400
        assert missing_scope.json()["error"]["code"] == "VALIDATION_ERROR"

        rejected = await client.post(
            f"/api/sessions/{session_id}/approvals/{approval['approval_id']}",
            json={"decision": "reject", "note": "先别删"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"

        again = await client.post(
            f"/api/sessions/{session_id}/approvals/{approval['approval_id']}",
            json={"decision": "reject", "note": "再拒一次"},
        )
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "APPROVAL_ALREADY_DECIDED"

        await _drain(app)
        events = (
            await client.get(f"/api/sessions/{session_id}/events")
        ).json()["items"]
        types = [item["type"] for item in events]
        assert "approval/requested" in types
        assert "approval/decided" in types
        blocked = next(item for item in events if item["type"] == "tool/call_blocked")
        assert blocked["payload"]["blocker"] == "approval"
        assert types[-1] == "turn/finished"
        assert any(
            item["role"] == "tool" and "先别删" in item["content"] for item in seen
        )
        # 审计库（audit.db）与事件流双写
        audit_items = app.state.audit.list(session_id=session_id, category="approval")
        assert [item.action for item in audit_items] == ["decided", "requested"]


async def test_api_expired_approval_returns_409(make_client, workspace):
    client, app = make_client(
        ScriptedProvider(
            [_bash_call(), ProviderResponse(content="超时了", model="fake")]
        ),
        environ={"WCA_SAFETY_APPROVAL_TIMEOUT_S": "0"},
    )
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "删 build"}
        )
        await _drain(app)
        approvals = (
            await client.get(f"/api/sessions/{session_id}/approvals")
        ).json()["items"]
        assert approvals and approvals[0]["status"] == "expired"
        response = await client.post(
            f"/api/sessions/{session_id}/approvals/{approvals[0]['approval_id']}",
            json={"decision": "approve", "scope": "once"},
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "APPROVAL_EXPIRED"
