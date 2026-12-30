"""F-38 trace 回放：引擎落 span 树，`GET /api/sessions/{id}/trace` 可回放一次完整任务。"""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse, ToolCall, Usage
from app.provider.fake import ScriptedProvider
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    (path / "a.txt").write_text("hello\n", encoding="utf-8")
    return path


def _client(tmp_path, provider):
    config = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            "WCA_STORE_AUDIT_DB": str(tmp_path / "audit.db"),
        },
        secret_file=None,
    )
    app = create_app(config, provider=provider)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return client, app


async def test_engine_records_span_tree_and_trace_api_replays_it(workspace, tmp_path):
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", args={"path": "a.txt"}),),
                usage=Usage(input_tokens=10, cached_tokens=2, output_tokens=3),
                model="fake",
                finish_reason="tool_use",
            ),
            ProviderResponse(
                content="读完了",
                usage=Usage(input_tokens=20, cached_tokens=0, output_tokens=5),
                model="fake",
            ),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        sent = await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "读 a.txt"}
        )
        assert sent.status_code == 202
        turn_id = sent.json()["turn_id"]
        while app.state.turn_tasks:
            await asyncio.gather(*list(app.state.turn_tasks))

        response = await client.get(
            f"/api/sessions/{session_id}/trace", params={"turn_id": turn_id}
        )
        assert response.status_code == 200
        spans = response.json()["spans"]
        by_name = {}
        for span in spans:
            by_name.setdefault(span["name"], []).append(span)

        assert len(by_name["turn"]) == 1
        root = by_name["turn"][0]
        assert root["parent_id"] is None
        assert root["attrs"]["status"] == "finished"
        assert root["attrs"]["stop_reason"] == "end_turn"
        assert root["attrs"]["steps"] == 2

        assert len(by_name["step.1"]) == 1 and len(by_name["step.2"]) == 1
        assert by_name["step.1"][0]["parent_id"] == root["span_id"]
        assert by_name["step.2"][0]["parent_id"] == root["span_id"]

        model_spans = by_name["model.request"]
        assert len(model_spans) == 2
        assert all(span["parent_id"] in {by_name["step.1"][0]["span_id"], by_name["step.2"][0]["span_id"]} for span in model_spans)
        first_model = next(
            span for span in model_spans if span["parent_id"] == by_name["step.1"][0]["span_id"]
        )
        assert first_model["attrs"]["ok"] is True
        assert first_model["attrs"]["model"] == "fake"
        assert first_model["attrs"]["input_tokens"] == 10
        assert first_model["attrs"]["output_tokens"] == 3

        tool_spans = by_name["tool.read_file"]
        assert len(tool_spans) == 1
        assert tool_spans[0]["parent_id"] == by_name["step.1"][0]["span_id"]
        assert tool_spans[0]["attrs"]["ok"] is True
        assert tool_spans[0]["attrs"]["tool_call_id"] == "c1"
        assert all(span["duration_ms"] >= 0 for span in spans)

        # 不带 turn_id 返回会话全部 span；未知会话 404
        all_spans = (
            await client.get(f"/api/sessions/{session_id}/trace")
        ).json()["spans"]
        assert len(all_spans) == len(spans)
        missing = await client.get("/api/sessions/nope/trace")
        assert missing.status_code == 404
