"""F-35 验收：重启后端后历史可恢复（会话、事件、工具输出全文、沙箱模式）。"""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    (path / "a.txt").write_text("第一行\n", encoding="utf-8")
    return path


def _make_app(tmp_path, provider):
    config = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            # H2：本文件验证重启恢复语义，显式开启服务端开关（默认关闭见 test_api_auth_h2）
            "WCA_SANDBOX_ALLOW_HOST_MODE": "true",
        },
        secret_file=None,
    )
    return create_app(config, provider=provider)


async def _drain(app) -> None:
    while app.state.turn_tasks:
        await asyncio.gather(*list(app.state.turn_tasks))


async def test_history_survives_backend_restart(tmp_path, workspace):
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", args={"path": "a.txt"}),),
                model="fake",
                finish_reason="tool_use",
            ),
            ProviderResponse(content="读完了", model="fake"),
        ]
    )
    app = _make_app(tmp_path, provider)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()
        session_id = created["id"]
        await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "调试"},
        )
        await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "读 a.txt"}
        )
        await _drain(app)
        before = (await client.get(f"/api/sessions/{session_id}/events")).json()

    assert before["last_seq"] > 0

    # "重启"：同一事件库上再起一个应用实例
    restarted = _make_app(tmp_path, ScriptedProvider([]))
    async with AsyncClient(
        transport=ASGITransport(app=restarted), base_url="http://test"
    ) as client:
        listed = (await client.get("/api/sessions")).json()
        assert [item["id"] for item in listed["items"]] == [session_id]
        assert listed["items"][0]["last_seq"] == before["last_seq"]

        after = (await client.get(f"/api/sessions/{session_id}/events")).json()
        assert after["items"] == before["items"]
        assert after["last_seq"] == before["last_seq"]

        # 沙箱模式按事件库恢复，不因为重启退回容器
        mode = (await client.get(f"/api/sessions/{session_id}/sandbox-mode")).json()
        assert mode == {"mode": "host"}

        # 工具输出全文也恢复了：新一轮送模型的消息里用的是全文而不是摘要
        restored = restarted.state.store.get(session_id)
        assert restored is not None
        assert "第一行" in restored.tool_outputs["c1"]
