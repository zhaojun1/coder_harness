"""M0-SEC H2 回归：信任模式服务端开关 + 可选 Bearer 鉴权。

修复前：切 host 只需请求体 confirm=true（无服务端开关）；auth.token 从未被读取。
每条测试都针对其中一个具体缺口，逻辑变化即变红。
"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.sandbox import ModeSwitchError, SandboxManager
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def _client(tmp_path, *, auth_token="", allow_host=False, provider=None):
    config = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            "WCA_SANDBOX_ALLOW_HOST_MODE": "true" if allow_host else "false",
            "WCA_AUTH_TOKEN": auth_token,
        },
        secret_file=None,
    )
    app = create_app(config, provider=provider)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _create_session(client, workspace) -> str:
    response = await client.post("/api/sessions", json={"workdir": str(workspace)})
    assert response.status_code == 201
    return response.json()["id"]


async def test_host_mode_disabled_by_default_even_with_confirm(tmp_path, workspace):
    """服务端未开启时，请求体 confirm=true + reason 也不能切 host。"""
    async with _client(tmp_path, allow_host=False) as client:
        session_id = await _create_session(client, workspace)
        response = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "应该被服务端拒绝"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "CONFIRM_REQUIRED"
        assert (await client.get(f"/api/sessions/{session_id}/sandbox-mode")).json() == {
            "mode": "container"
        }


async def test_host_mode_allowed_when_server_switch_on(tmp_path, workspace):
    """服务端显式开启后，confirm + reason 仍要求满足，满足则切换成功。"""
    async with _client(tmp_path, allow_host=True) as client:
        session_id = await _create_session(client, workspace)
        missing_confirm = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "reason": "调试"},
        )
        assert missing_confirm.status_code == 400
        ok = await client.post(
            f"/api/sessions/{session_id}/sandbox-mode",
            json={"mode": "host", "confirm": True, "reason": "调试"},
        )
        assert ok.status_code == 200
        assert ok.json()["mode"] == "host"


async def test_auth_disabled_when_no_token(tmp_path, workspace):
    """未配置 auth.token 时保持内网自用：匿名可访问，不影响既有行为。"""
    async with _client(tmp_path, auth_token="") as client:
        assert (await client.get("/api/sessions")).status_code == 200


async def test_auth_rejects_anonymous_and_wrong_token(tmp_path, workspace):
    """配置 token 后：匿名与错误 token 都 401，health 仍放行。"""
    async with _client(tmp_path, auth_token="s3cret") as client:
        assert (await client.get("/api/sessions")).status_code == 401
        wrong = await client.get(
            "/api/sessions", headers={"Authorization": "Bearer wrong"}
        )
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "UNAUTHORIZED"
        assert (await client.get("/api/health")).status_code == 200


async def test_auth_accepts_correct_token(tmp_path, workspace):
    """正确 Bearer token 可正常访问受保护端点。"""
    async with _client(tmp_path, auth_token="s3cret") as client:
        response = await client.get(
            "/api/sessions", headers={"Authorization": "Bearer s3cret"}
        )
        assert response.status_code == 200


async def test_token_scheme_case_insensitive(tmp_path, workspace):
    """Bearer scheme 大小写不敏感（RFC 6750）。"""
    async with _client(tmp_path, auth_token="s3cret") as client:
        assert (
            await client.get(
                "/api/sessions", headers={"Authorization": "bearer s3cret"}
            )
        ).status_code == 200


async def test_persisted_host_is_downgraded_when_switch_off(tmp_path, workspace):
    """存量 host 会话在开关关闭重建后不得恢复 host（审查高危 H2-2）。"""
    events: list = []
    manager_on = SandboxManager(
        config=load_config(
            environ={"WCA_SANDBOX_ALLOW_HOST_MODE": "true"}, secret_file=None
        ),
        emit=lambda t, p: events.append((t, p)),
    )
    manager_on.restore_mode("s1", "host")
    assert manager_on.mode("s1") == "host"

    manager_off = SandboxManager(
        config=load_config(environ={}, secret_file=None),
        emit=lambda t, p: None,
    )
    manager_off.restore_mode("s1", "host")
    assert manager_off.mode("s1") == "container"
    assert manager_off.world("s1", str(workspace)).mode() == "container"


async def test_switch_host_noop_cannot_bypass_switch_off(tmp_path, workspace):
    """已恢复成 host 的会话，请求 host（mode==current）也不能借快捷返回绕过开关。"""
    manager_off = SandboxManager(
        config=load_config(environ={}, secret_file=None),
        emit=lambda t, p: None,
    )
    # 绕过 restore 直接注入内部状态，模拟存量脏数据
    manager_off._modes["s1"] = "host"
    with pytest.raises(ModeSwitchError):
        await manager_off.switch_mode("s1", str(workspace), "host")
