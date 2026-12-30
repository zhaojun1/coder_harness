"""F-02 发消息唤醒引擎 + 事件列表（假 provider，文本回复，不触发沙箱）。"""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse
from app.provider.fake import ScriptedProvider
from app.server.app import create_app

pytestmark = pytest.mark.integration


class BlockingProvider:
    """第一次请求挂起直到 release 被 set；用来制造"轮次进行中"。"""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def complete(self, **kwargs) -> ProviderResponse:
        await self.release.wait()
        return ProviderResponse(content="完成", model="fake")


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture()
def make_client(tmp_path):
    def factory(provider=None):
        config = load_config(
            environ={
                "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
                "WCA_LOG_DIR": str(tmp_path / "logs"),
                "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            },
            secret_file=None,
        )
        app = create_app(config, provider=provider)
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        return client, app

    return factory


async def _drain(app) -> None:
    while app.state.turn_tasks:
        await asyncio.gather(*list(app.state.turn_tasks))


async def _create_session(client, workspace) -> str:
    response = await client.post("/api/sessions", json={"workdir": str(workspace)})
    assert response.status_code == 201
    return response.json()["id"]


async def test_message_starts_turn_and_events_are_recorded(make_client, workspace):
    client, app = make_client(
        ScriptedProvider([ProviderResponse(content="回答", model="fake")])
    )
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "你好"}
        )
        assert response.status_code == 202
        body = response.json()
        assert body["user_seq"] == 2  # session/created 是 seq=1
        await _drain(app)

        events = (await client.get(f"/api/sessions/{session_id}/events")).json()
        assert [item["type"] for item in events["items"]] == [
            "session/created",
            "user/message",
            "turn/started",
            "assistant/message",
            "audit/recorded",
            "budget/updated",
            "turn/finished",
        ]
        assert [item["seq"] for item in events["items"]] == [1, 2, 3, 4, 5, 6, 7]
        assert events["last_seq"] == 7
        assert events["next_cursor"] is None
        assert events["items"][1]["payload"]["content"] == "你好"
        assert events["items"][6]["payload"]["stop_reason"] == "end_turn"


async def test_second_message_conflicts_while_turn_runs(make_client, workspace):
    provider = BlockingProvider()
    client, app = make_client(provider)
    async with client:
        session_id = await _create_session(client, workspace)
        first = await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "第一条"}
        )
        assert first.status_code == 202

        second = await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "第二条"}
        )
        assert second.status_code == 409
        error = second.json()["error"]
        assert error["code"] == "TURN_IN_PROGRESS"
        assert error["details"]["turn_id"] == first.json()["turn_id"]

        provider.release.set()
        await _drain(app)


async def test_interrupt_stops_running_turn(make_client, workspace):
    """F-06：中断进行中的轮次，事件落 turn/interrupted，会话不再被占用。"""
    provider = BlockingProvider()
    client, app = make_client(provider)
    async with client:
        session_id = await _create_session(client, workspace)
        await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "你好"}
        )
        response = await client.post(f"/api/sessions/{session_id}/interrupt")
        assert response.status_code == 200
        assert response.json()["interrupted"] is True
        await _drain(app)

        events = (await client.get(f"/api/sessions/{session_id}/events")).json()
        assert events["items"][-1]["type"] == "turn/interrupted"
        detail = (await client.get(f"/api/sessions/{session_id}")).json()
        assert detail["active_turn_id"] is None


async def test_interrupt_without_running_turn_returns_404(make_client, workspace):
    client, _ = make_client(ScriptedProvider([]))
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(f"/api/sessions/{session_id}/interrupt")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NO_ACTIVE_TURN"


async def test_empty_message_is_rejected(make_client, workspace):
    client, _ = make_client(ScriptedProvider([]))
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "   "}
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_message_to_unknown_session_returns_404(make_client):
    client, _ = make_client(ScriptedProvider([]))
    async with client:
        response = await client.post(
            "/api/sessions/不存在/messages", json={"content": "你好"}
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_idempotency_key_returns_same_turn(make_client, workspace):
    provider = BlockingProvider()
    client, app = make_client(provider)
    async with client:
        session_id = await _create_session(client, workspace)
        url = f"/api/sessions/{session_id}/messages"
        first = await client.post(
            url, json={"content": "你好"}, headers={"Idempotency-Key": "k1"}
        )
        second = await client.post(
            url, json={"content": "你好"}, headers={"Idempotency-Key": "k1"}
        )
        assert first.status_code == 202
        assert second.status_code == 202
        assert second.json()["turn_id"] == first.json()["turn_id"]

        provider.release.set()
        await _drain(app)


async def test_events_pagination(make_client, workspace):
    client, app = make_client(
        ScriptedProvider([ProviderResponse(content="回答", model="fake")])
    )
    async with client:
        session_id = await _create_session(client, workspace)
        await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "你好"}
        )
        await _drain(app)

        page = (
            await client.get(f"/api/sessions/{session_id}/events?after_seq=2&limit=2")
        ).json()
        assert [item["seq"] for item in page["items"]] == [3, 4]
        assert page["next_cursor"] == "4"
        assert page["last_seq"] == 7

        rest = (
            await client.get(
                f"/api/sessions/{session_id}/events?after_seq={page['next_cursor']}"
            )
        ).json()
        assert [item["seq"] for item in rest["items"]] == [5, 6, 7]
        assert rest["next_cursor"] is None


async def test_events_reject_invalid_limit(make_client, workspace):
    client, _ = make_client(ScriptedProvider([]))
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.get(f"/api/sessions/{session_id}/events?limit=0")
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_turn_fails_loudly_without_provider_config(make_client, workspace):
    # 不注入 provider：默认 kind=openai，但没配 base_url / model，轮次必须明确失败
    client, app = make_client()
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "你好"}
        )
        assert response.status_code == 202
        await _drain(app)

        events = (await client.get(f"/api/sessions/{session_id}/events")).json()
        assert [item["type"] for item in events["items"]][-2:] == [
            "error/raised",
            "turn/failed",
        ]
        assert events["items"][-1]["payload"]["error_code"] == "PROVIDER_MISCONFIGURED"
        # 轮次失败后不占用会话，可以继续发消息
        detail = (await client.get(f"/api/sessions/{session_id}")).json()
        assert detail["active_turn_id"] is None
