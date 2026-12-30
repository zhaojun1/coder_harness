"""F-34 引擎视角：主模型不可用自动切备用；摘要走便宜模型。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderError, ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.provider.routing import RoutingProvider
from app.sandbox import ExecResult
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration

SUMMARY = """## 任务目标
读取 a.txt 并总结
## 已确认结论
a.txt 存在
## 已改文件与关键位置
无
## 工作区状态
干净
## 未解决问题
无
## 下一步动作
给出总结"""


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


class PrimaryDownProvider:
    def __init__(self) -> None:
        self.models: list[str] = []

    async def complete(self, *, model: str, **kwargs: Any) -> ProviderResponse:
        self.models.append(model)
        if model == "primary":
            raise ProviderError("PROVIDER_UNREACHABLE", "主模型不可达", recoverable=True)
        return ProviderResponse(content="备用模型回答", model=model)


async def test_engine_falls_back_to_backup_model(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    inner = PrimaryDownProvider()
    config = load_config(
        environ={
            "WCA_PROVIDER_MODEL": "primary",
            "WCA_PROVIDER_FALLBACK_MODEL": "backup",
        },
        secret_file=None,
    )
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(),
        provider=RoutingProvider(inner, fallback_model="backup", primary_model="primary"),
        config=config,
    )
    turn_id, _ = engine.begin_turn(session.id, "你好")
    await engine.run_turn(session.id, turn_id)

    assert inner.models == ["primary", "backup"]
    messages = [e for e in session.events if e.type == "assistant/message"]
    assert messages[-1].payload["content"] == "备用模型回答"
    assert messages[-1].payload["usage"]["model"] == "backup"
    assert session.events[-1].type == "turn/finished"
    assert session.events[-1].payload["stop_reason"] == "end_turn"


def _call(call_id: str, name: str, args: dict) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
    )


async def test_summary_uses_configured_cheap_model(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hello\n", encoding="utf-8")
    provider = ScriptedProvider(
        [
            _call("c1", "read_file", {"path": "a.txt"}),
            _call("c2", "compact", {"reason": "总结一下"}),
            ProviderResponse(content=SUMMARY, model="cheap"),
            ProviderResponse(content="完成", model="strong"),
        ]
    )
    config = load_config(
        environ={
            "WCA_PROVIDER_MODEL": "strong",
            "WCA_PROVIDER_SUMMARY_MODEL": "cheap",
            "WCA_CONTEXT_SUMMARIZE_WINDOW_TOKENS": "1000000",
            "WCA_CONTEXT_SUMMARIZE_KEEP_RECENT_STEPS": "1",
        },
        secret_file=None,
    )
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(),
        provider=provider,
        config=config,
    )
    turn_id, _ = engine.begin_turn(session.id, "读取 a.txt")
    await engine.run_turn(session.id, turn_id)

    summary_calls = [call for call in provider.calls if call["tools"] == []]
    main_calls = [call for call in provider.calls if call["tools"]]
    assert len(summary_calls) == 1
    assert summary_calls[0]["model"] == "cheap"
    assert main_calls and all(call["model"] == "strong" for call in main_calls)
    summarized = [e for e in session.events if e.type == "context/summarized"]
    assert summarized and summarized[0].payload["self_check_passed"] is True
