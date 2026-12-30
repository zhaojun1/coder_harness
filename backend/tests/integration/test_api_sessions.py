"""F-01 会话接口：创建 / 列表 / 详情 / 改标题 / 软删，以及错误码与错误体形状。"""

from __future__ import annotations

import json
import os

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture()
def app(tmp_path, workspace):
    config = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
        },
        secret_file=None,
    )
    return create_app(config)


@pytest.fixture()
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


async def _create(client, workspace, title=""):
    response = await client.post(
        "/api/sessions", json={"workdir": str(workspace), "title": title}
    )
    assert response.status_code == 201
    return response.json()


async def test_create_returns_session_object(client, workspace):
    body = await _create(client, workspace, title="演示")
    assert body["title"] == "演示"
    assert body["workdir"] == os.path.realpath(str(workspace))
    assert body["sandbox_mode"] == "container"
    assert body["status"] == "active"
    assert body["last_seq"] == 1  # session/created
    assert body["active_turn_id"] is None


async def test_create_rejects_workdir_outside_allowed_roots(client, tmp_path):
    outside = tmp_path.parent / "elsewhere"
    outside.mkdir()
    response = await client.post("/api/sessions", json={"workdir": str(outside)})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PATH_NOT_ALLOWED"


async def test_create_rejects_missing_workdir(client, tmp_path):
    response = await client.post(
        "/api/sessions", json={"workdir": str(tmp_path / "不存在")}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_create_rejects_body_without_workdir(client):
    response = await client.post("/api/sessions", json={})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"]["errors"][0]["loc"] == ["body", "workdir"]


async def test_list_returns_sessions_newest_first(client, workspace):
    first = await _create(client, workspace, title="一")
    second = await _create(client, workspace, title="二")
    response = await client.get("/api/sessions")
    assert response.status_code == 200
    body = response.json()
    assert body["next_cursor"] is None
    assert [item["id"] for item in body["items"]] == [second["id"], first["id"]]


async def test_get_unknown_session_returns_404(client):
    response = await client.get("/api/sessions/不存在")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_patch_title_updates_session_and_emits_event(client, workspace):
    created = await _create(client, workspace, title="原标题")
    response = await client.patch(
        f"/api/sessions/{created['id']}", json={"title": "新标题"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["title"] == "新标题"
    assert body["last_seq"] == 2  # session/updated


async def test_patch_rejects_unknown_status(client, workspace):
    created = await _create(client, workspace)
    response = await client.patch(
        f"/api/sessions/{created['id']}", json={"status": "deleted"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_delete_is_soft_and_hides_session(client, workspace):
    created = await _create(client, workspace)
    response = await client.delete(f"/api/sessions/{created['id']}")
    assert response.status_code == 200
    assert response.json()["status"] == "deleted"

    assert (await client.get(f"/api/sessions/{created['id']}")).status_code == 404
    listed = await client.get("/api/sessions")
    assert listed.json()["items"] == []


async def test_error_body_shape_and_trace_id_header(client):
    response = await client.get("/api/sessions/不存在")
    assert set(response.json()["error"]) == {"code", "message", "details"}
    assert response.headers["X-Trace-Id"]
