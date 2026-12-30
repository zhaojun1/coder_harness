"""F-37 成本累计：引擎落账本与 budget/updated 事件，`GET /cost` 与事件口径一致。"""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse, Usage
from app.provider.fake import ScriptedProvider
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def _client(tmp_path, provider) -> tuple[AsyncClient, object]:
    config = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            "WCA_PROVIDER_PRICE_INPUT_USD_PER_1M": "2",
            "WCA_PROVIDER_PRICE_OUTPUT_USD_PER_1M": "8",
            "WCA_BUDGET_SESSION_USD": "1.0",
        },
        secret_file=None,
    )
    app = create_app(config, provider=provider)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return client, app


async def _drain(app) -> None:
    while app.state.turn_tasks:
        await asyncio.gather(*list(app.state.turn_tasks))


async def _send(client, app, session_id: str, content: str) -> dict:
    response = await client.post(
        f"/api/sessions/{session_id}/messages", json={"content": content}
    )
    assert response.status_code == 202
    await _drain(app)
    events = (
        await client.get(f"/api/sessions/{session_id}/events?limit=500")
    ).json()["items"]
    budget = [item for item in events if item["type"] == "budget/updated"][-1]
    return {"turn_id": response.json()["turn_id"], "budget": budget, "events": events}


async def test_cost_accumulates_across_turns_and_matches_event(workspace, tmp_path):
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="第一轮",
                model="fake",
                usage=Usage(input_tokens=1000, cached_tokens=400, output_tokens=500),
            ),
            ProviderResponse(
                content="第二轮",
                model="fake",
                usage=Usage(input_tokens=500, cached_tokens=0, output_tokens=300),
            ),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]

        first = await _send(client, app, session_id, "第一问")
        assert first["budget"]["payload"] == {
            "session_total_usd": 0.006,
            "turn_usd": 0.006,
            "budget_usd": 1.0,
            "remaining_usd": 0.994,
        }
        types = [item["type"] for item in first["events"]]
        assert types.index("budget/updated") < types.index("turn/finished")
        usage = next(
            item["payload"]["usage"]
            for item in first["events"]
            if item["type"] == "assistant/message"
        )
        assert usage["cost_usd"] == 0.006

        second = await _send(client, app, session_id, "第二问")
        # 第二轮: (500 * 2 + 300 * 8) / 1e6 = 0.0034
        assert second["budget"]["payload"] == {
            "session_total_usd": 0.0094,
            "turn_usd": 0.0034,
            "budget_usd": 1.0,
            "remaining_usd": 0.9906,
        }

        cost = (await client.get(f"/api/sessions/{session_id}/cost")).json()
        assert cost == {
            "session_usd": 0.0094,
            "turn_usd": 0.0034,
            "budget_usd": 1.0,
            "remaining_usd": 0.9906,
            "input_tokens": 1500,
            "cached_tokens": 400,
            "output_tokens": 800,
        }
        first_cost = (
            await client.get(
                f"/api/sessions/{session_id}/cost?turn_id={first['turn_id']}"
            )
        ).json()
        assert first_cost["turn_usd"] == 0.006
        assert first_cost["session_usd"] == 0.0094


async def test_cost_of_new_session_is_zero_and_unknown_session_is_404(
    workspace, tmp_path
):
    client, _ = _client(tmp_path, ScriptedProvider([]))
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        cost = (await client.get(f"/api/sessions/{session_id}/cost")).json()
        assert cost == {
            "session_usd": 0.0,
            "turn_usd": 0.0,
            "budget_usd": 1.0,
            "remaining_usd": 1.0,
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
        }
        missing = await client.get("/api/sessions/不存在/cost")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"
