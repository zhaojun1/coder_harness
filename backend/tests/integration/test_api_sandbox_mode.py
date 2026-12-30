"""F-13 沙箱模式端点：读取、切换、二次确认、审计与轮次保护。"""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse
from app.server.app import create_app

pytestmark = pytest.mark.integration


class BlockingProvider:
    """让轮次挂住，用来验证"轮次进行中不能切换"。"""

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
                # H2：本文件测切换端点本身，显式开启服务端开关（默认关闭见 test_api_auth_h2）
                "WCA_SANDBOX_ALLOW_HOST_MODE": "true",
            },
            secret_file=None,
        )
        app = create_app(config, provider=provider)
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        return client, app

    return factory


async def _create_session(client, workspace) -> str:
    response = await client.post("/api/sessions", json={"workdir": str(workspace)})
    assert response.status_code == 201
    return response.json()["id"]


async def _types(client, session_id: str) -> list[str]:
    events = (await client.get(f"/api/sessions/{session_id}/events")).json()
    return [item["type"] for item in events["items"]]


async def test_default_mode_is_container(make_client, workspace):
    client, _ = make_client()
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.get(f"/api/sessions/{session_id}/sandbox-mode")
        assert response.status_code == 200
        assert response.json() == {"mode": "container"}


async def test_switch_to_host_requires_confirm(make_client, workspace):
    client, _ = make_client()
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "reason": "调试"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "CONFIRM_REQUIRED"
        assert (await client.get(f"/api/sessions/{session_id}/sandbox-mode")).json() == {
            "mode": "container"
        }


async def test_switch_to_host_requires_reason(make_client, workspace):
    client, _ = make_client()
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "   "},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "CONFIRM_REQUIRED"


async def test_switch_to_host_writes_events_and_audit(make_client, workspace):
    client, _ = make_client()
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "需要宿主机工具链"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "host"
        assert body["changed_at"]

        types = await _types(client, session_id)
        assert "sandbox/mode_changed" in types
        assert "audit/recorded" in types

        events = (await client.get(f"/api/sessions/{session_id}/events")).json()["items"]
        changed = next(item for item in events if item["type"] == "sandbox/mode_changed")
        assert changed["payload"]["from"] == "container"
        assert changed["payload"]["to"] == "host"
        assert changed["payload"]["reason"] == "需要宿主机工具链"
        audit = next(item for item in events if item["type"] == "audit/recorded")
        assert audit["payload"]["category"] == "mode"

        assert (await client.get(f"/api/sessions/{session_id}/sandbox-mode")).json() == {
            "mode": "host"
        }
        detail = (await client.get(f"/api/sessions/{session_id}")).json()
        assert detail["sandbox_mode"] == "host"


async def test_switch_back_to_container_needs_no_confirm(make_client, workspace):
    client, _ = make_client()
    async with client:
        session_id = await _create_session(client, workspace)
        await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "临时"},
        )
        response = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode", json={"mode": "container"}
        )
        assert response.status_code == 200
        assert response.json()["mode"] == "container"


async def test_unknown_mode_is_rejected(make_client, workspace):
    client, _ = make_client()
    async with client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "root", "confirm": True, "reason": "x"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
        assert response.json()["error"]["details"]["field"] == "mode"


async def test_unknown_session_returns_404(make_client):
    client, _ = make_client()
    async with client:
        assert (await client.get("/api/sessions/不存在/sandbox-mode")).status_code == 404
        response = await client.post(
            "/api/sessions/不存在/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "x"},
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_switch_is_refused_while_a_turn_runs(make_client, workspace):
    provider = BlockingProvider()
    client, app = make_client(provider)
    async with client:
        session_id = await _create_session(client, workspace)
        started = await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "你好"}
        )
        assert started.status_code == 202

        response = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "x"},
        )
        assert response.status_code == 409
        error = response.json()["error"]
        assert error["code"] == "TURN_IN_PROGRESS"
        assert error["details"]["turn_id"] == started.json()["turn_id"]

        provider.release.set()
        while app.state.turn_tasks:
            await asyncio.gather(*list(app.state.turn_tasks))
