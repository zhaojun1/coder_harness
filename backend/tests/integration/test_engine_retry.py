"""F-33 引擎视角：provider 注入瞬时故障后自动恢复，轮次正常完成。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderError, ProviderResponse
from app.provider.retry import RetryingProvider
from app.sandbox import ExecResult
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
    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return FakeWorld()


class FlakyProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, **kwargs) -> ProviderResponse:
        self.calls += 1
        if self.calls == 1:
            raise ProviderError("PROVIDER_TIMEOUT", "超时", recoverable=True)
        return ProviderResponse(content="恢复了", model="fake")


async def test_engine_recovers_from_transient_provider_failure(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = SessionStore()
    session = store.create(workdir=str(workspace))

    async def no_sleep(delay: float) -> None:
        return None

    provider = FlakyProvider()
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(),
        provider=RetryingProvider(
            provider, sleep=no_sleep, rand=lambda: 0.0
        ),
        config=load_config(environ={}, secret_file=None),
    )
    turn_id, _ = engine.begin_turn(session.id, "你好")
    await engine.run_turn(session.id, turn_id)

    assert provider.calls == 2
    messages = [e for e in session.events if e.type == "assistant/message"]
    assert messages[-1].payload["content"] == "恢复了"
    assert session.events[-1].type == "turn/finished"
    assert session.active_turn_id is None
