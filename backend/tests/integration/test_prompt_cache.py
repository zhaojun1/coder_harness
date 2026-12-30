"""F-27 prompt cache 友好：稳定前缀跨步骤不变，缓存命中写进事件、审计与日志。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import load_config
from app.context.prompt import PROMPT_VERSION, assemble_system_prompt
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall, Usage
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.store.audit import SqliteAuditStore
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class FakeWorld:
    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False)

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class FakeSandbox:
    def __init__(self, world: FakeWorld) -> None:
        self._world = world

    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return self._world


async def test_stable_prefix_and_cache_hit_are_observable(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    (workdir / "a.txt").write_text("hello\n", encoding="utf-8")
    registry = build_default_registry()
    expected = assemble_system_prompt(registry.list_definitions())

    def first(messages):
        return ProviderResponse(
            content="",
            tool_calls=(ToolCall(id="r1", name="read_file", args={"path": "a.txt"}),),
            model="fake",
            finish_reason="tool_use",
            usage=Usage(input_tokens=100, cached_tokens=0, output_tokens=10),
        )

    def second(messages):
        return ProviderResponse(
            content="读完了",
            model="fake",
            usage=Usage(input_tokens=100, cached_tokens=64, output_tokens=10),
        )

    provider = ScriptedProvider([first, second])
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    audit = SqliteAuditStore(tmp_path / "audit.db")
    engine = Engine(
        store=store,
        registry=registry,
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
        audit=audit,
    )
    turn_id, _ = engine.begin_turn(session.id, "读 a.txt")
    await engine.run_turn(session.id, turn_id)

    # 两次模型请求的稳定前缀与工具 schema 完全一致，只有动态后缀随步骤变化
    assert len(provider.calls) == 2
    first_system = provider.calls[0]["messages"][0]["content"]
    second_system = provider.calls[1]["messages"][0]["content"]
    assert first_system.startswith(expected.stable)
    assert second_system.startswith(expected.stable)
    assert first_system[: len(expected.stable)] == second_system[: len(expected.stable)]
    assert first_system != second_system  # 动态后缀里步数变了
    assert provider.calls[0]["tools"] == provider.calls[1]["tools"]

    # 事件里能直接看到缓存命中
    assistant_events = [e for e in session.events if e.type == "assistant/message"]
    assert assistant_events[-1].payload["usage"]["cached_tokens"] == 64
    assert assistant_events[-1].payload["usage"]["input_tokens"] == 100

    # 外发审计带前缀哈希与缓存命中率
    outbound = audit.list(session_id=session.id, category="outbound")
    assert len(outbound) == 2
    for item in outbound:
        assert item.detail["prompt_sha256"] == expected.stable_sha256
        assert item.detail["prompt_version"] == PROMPT_VERSION
    assert sorted(item.detail["cached_tokens"] for item in outbound) == [0, 64]
    latest = max(outbound, key=lambda item: item.detail["cached_tokens"])
    assert latest.detail["cache_hit_ratio"] == 0.64
    earliest = min(outbound, key=lambda item: item.detail["cached_tokens"])
    assert earliest.detail["cache_hit_ratio"] == 0.0
