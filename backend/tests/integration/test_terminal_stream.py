"""F-43 只读终端：bash 输出边执行边通过 SSE 推送，帧结构与主事件流一致。"""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.server.app import create_app
from app.server.terminal import TerminalHub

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


async def _open_stream(app, path: str):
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
        "headers": [(b"host", b"test")],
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
    frames: list[dict] = []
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
                frames.append(current)
                current = {}
    return frames


async def test_terminal_streams_bash_output_before_command_ends(
    make_client, tmp_path, monkeypatch
):
    monkeypatch.setattr("app.server.app.HEARTBEAT_S", 0.05)
    command = "python3 stream_demo.py"
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="bash", args={"command": command}),
                ),
                model="fake",
                finish_reason="tool_use",
            ),
            ProviderResponse(content="命令结束了", model="fake"),
        ]
    )
    client, app = make_client(provider)
    async with client:
        workspace = tmp_path / "workspace"
        workspace.mkdir(exist_ok=True)
        (workspace / "stream_demo.py").write_text(
            "import time\n"
            "print('第一行', flush=True)\n"
            "time.sleep(0.3)\n"
            "print('第二行')\n",
            encoding="utf-8",
        )
        session = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()
        session_id = session["id"]
        # 用宿主执行世界跑真实子进程（容器模式不在单测里起 docker）
        app.state.sandbox.restore_mode(session_id, "host")
        task, messages, headers = await _open_stream(
            app, f"/api/sessions/{session_id}/terminal"
        )
        try:
            assert headers["content-type"].startswith("text/event-stream")
            await client.post(
                f"/api/sessions/{session_id}/messages", json={"content": "跑命令"}
            )
            first = await _read_until(messages, "第一行")
            # 第一行到的时候命令还在 sleep，不能等命令结束才推
            assert "第二行" not in first
            second = await _read_until(messages, "第二行")
        finally:
            await _close(task)

    frames = _parse(first + second)
    assert frames, "应收到 terminal/output 帧"
    assert all(frame["event"] == "terminal/output" for frame in frames)
    assert [frame["id"] for frame in frames] == [1, 2]
    assert frames[0]["data"]["type"] == "terminal/output"
    assert frames[0]["data"]["session_id"] == session_id
    assert frames[0]["data"]["payload"]["tool_call_id"] == "c1"
    merged = "".join(frame["data"]["payload"]["text"] for frame in frames)
    assert "第一行" in merged and "第二行" in merged


async def test_terminal_stream_of_unknown_session_returns_404(make_client):
    client, _ = make_client(ScriptedProvider([]))
    async with client:
        response = await client.get("/api/sessions/不存在/terminal")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_terminal_hub_queue_is_bounded():
    hub = TerminalHub()
    queue = hub.subscribe("s")
    limit = 256
    for index in range(limit + 50):
        hub.publish("s", {"text": str(index)})
    assert queue.qsize() == limit
    last = None
    while not queue.empty():
        last = queue.get_nowait()
    assert last["payload"]["text"] == str(limit + 49)
