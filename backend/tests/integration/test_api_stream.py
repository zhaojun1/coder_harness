"""F-03 SSE：帧格式（id / event / data）、按 seq 升序、空闲心跳。

不用 httpx 的 ASGITransport 读流：它会等 ASGI 应用整个返回，而 SSE 响应永不结束。
这里直接驱动 ASGI 应用，逐条读 `http.response.body`。
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse
from app.provider.fake import ScriptedProvider
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def make_client(tmp_path):
    def factory(provider):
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


async def _create_session(client, tmp_path) -> str:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    response = await client.post("/api/sessions", json={"workdir": str(workspace)})
    return response.json()["id"]


async def _open_stream(app, path: str, extra_headers: list[tuple[bytes, bytes]] | None = None):
    """起一个 GET 流式请求，返回 (应用任务, 消息队列, 响应头)。"""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), *(extra_headers or [])],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    messages: asyncio.Queue[dict] = asyncio.Queue()
    started: asyncio.Queue[dict] = asyncio.Queue()
    disconnect = asyncio.Event()
    requested = False

    async def receive() -> dict:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        # 真实服务器在客户端断开前不会一直吐请求体；这里阻塞，避免中间件空转
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        await messages.put(message)
        if message["type"] == "http.response.start":
            await started.put(message)

    task = asyncio.create_task(app(scope, receive, send))
    start = await asyncio.wait_for(started.get(), timeout=5)
    headers = {key.decode(): value.decode() for key, value in start["headers"]}
    return task, messages, headers


async def _read_until(messages: asyncio.Queue[dict], marker: str, timeout: float = 10.0) -> str:
    text = ""

    async def pump() -> str:
        nonlocal text
        while marker not in text:
            message = await messages.get()
            if message["type"] == "http.response.body":
                text += message.get("body", b"").decode("utf-8")
        return text

    return await asyncio.wait_for(pump(), timeout=timeout)


async def _close(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _parse(text: str) -> list[dict]:
    """把 SSE 文本解析成 [{id, event, data}]。"""
    events: list[dict] = []
    current: dict = {}
    for line in text.splitlines():
        if line.startswith("id: "):
            current["id"] = int(line[4:])
        elif line.startswith("event: "):
            current["event"] = line[7:]
        elif line.startswith("data: "):
            current["data"] = json.loads(line[6:])
        elif line == "":
            if current:
                events.append(current)
                current = {}
    return events


async def test_stream_pushes_events_in_seq_order(make_client, tmp_path):
    client, app = make_client(
        ScriptedProvider([ProviderResponse(content="回答", model="fake")])
    )
    async with client:
        session_id = await _create_session(client, tmp_path)
        task, messages, headers = await _open_stream(
            app, f"/api/sessions/{session_id}/stream"
        )
        try:
            assert headers["content-type"].startswith("text/event-stream")
            await client.post(
                f"/api/sessions/{session_id}/messages", json={"content": "你好"}
            )
            text = await _read_until(messages, "event: turn/finished")
        finally:
            await _close(task)

    events = _parse(text)
    assert [item["event"] for item in events] == [
        "user/message",
        "turn/started",
        "assistant/message",
        "audit/recorded",
        "budget/updated",
        "turn/finished",
    ]
    assert [item["id"] for item in events] == [2, 3, 4, 5, 6, 7]
    assert [item["data"]["seq"] for item in events] == [2, 3, 4, 5, 6, 7]
    assert events[0]["data"]["session_id"] == session_id
    assert events[0]["data"]["schema_version"] == 1


async def test_stream_sends_heartbeat_when_idle(make_client, tmp_path, monkeypatch):
    monkeypatch.setattr("app.server.app.HEARTBEAT_S", 0.05)
    client, app = make_client(ScriptedProvider([]))
    async with client:
        session_id = await _create_session(client, tmp_path)
        task, messages, _ = await _open_stream(
            app, f"/api/sessions/{session_id}/stream"
        )
        try:
            text = await _read_until(messages, ": ping", timeout=5)
        finally:
            await _close(task)

    assert text.startswith(": ping")


async def test_stream_of_unknown_session_returns_404(make_client):
    client, _ = make_client(ScriptedProvider([]))
    async with client:
        response = await client.get("/api/sessions/不存在/stream")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_resume_backfills_after_last_event_id(make_client, tmp_path):
    """F-04：断线重连带 Last-Event-ID，服务端从它之后补发，不重不漏。"""
    client, app = make_client(
        ScriptedProvider([ProviderResponse(content="回答", model="fake")])
    )
    async with client:
        session_id = await _create_session(client, tmp_path)
        await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "你好"}
        )
        for _ in range(100):
            data = (await client.get(f"/api/sessions/{session_id}/events")).json()
            if data["last_seq"] >= 7:
                break
            await asyncio.sleep(0.05)

        task, messages, _ = await _open_stream(
            app,
            f"/api/sessions/{session_id}/stream",
            [(b"last-event-id", b"2")],
        )
        try:
            text = await _read_until(messages, "event: turn/finished", timeout=10)
        finally:
            await _close(task)

    events = _parse(text)
    # 断线前已收到 1、2，重连后只补 3、4、5、6、7
    assert [item["id"] for item in events] == [3, 4, 5, 6, 7]


async def test_invalid_last_event_id_is_rejected(make_client, tmp_path):
    client, _ = make_client(ScriptedProvider([]))
    async with client:
        session_id = await _create_session(client, tmp_path)
        response = await client.get(
            f"/api/sessions/{session_id}/stream", headers={"Last-Event-ID": "abc"}
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
