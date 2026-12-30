"""F-49 `/api/health`：形状、就绪与降级。"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def app(tmp_path):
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


async def test_health_ok_when_sandbox_available(client, monkeypatch):
    async def available(image: str, **kwargs) -> bool:
        return True

    monkeypatch.setattr("app.server.app.sandbox_available", available)
    response = await client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["sandbox_ok"] is True
    assert body["db_ok"] is True
    assert body["sandbox_mode"] == "container"
    assert body["version"] == "0.1.0"
    assert body["store"] == "sqlite"
    assert body["provider"] == "openai"
    assert body["uptime_s"] >= 0


async def test_health_degraded_when_sandbox_unavailable(client, monkeypatch):
    async def unavailable(image: str, **kwargs) -> bool:
        return False

    monkeypatch.setattr("app.server.app.sandbox_available", unavailable)
    body = (await client.get("/api/health")).json()
    assert body["status"] == "degraded"
    assert body["sandbox_ok"] is False
    assert body["db_ok"] is True


async def test_health_keeps_contract_fields(client, monkeypatch):
    async def available(image: str, **kwargs) -> bool:
        return True

    monkeypatch.setattr("app.server.app.sandbox_available", available)
    body = (await client.get("/api/health")).json()
    assert {
        "status",
        "version",
        "sandbox_mode",
        "db_ok",
        "sandbox_ok",
        "uptime_s",
    } <= set(body)


async def test_sandbox_probe_reports_false_for_missing_image():
    from app.sandbox.health import sandbox_available

    assert await sandbox_available("wca-image-that-does-not-exist:latest") is False
