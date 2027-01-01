"""F-28 阈值触发 LLM 摘要：事件、收尾与自检失败兜底。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall, Usage
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration

SUMMARY = """## 任务目标
读取 a.txt 并总结
## 已确认结论
a.txt 存在且可读
## 已改文件与关键位置
未改动文件
## 工作区状态
工作区干净
## 未解决问题
无
## 下一步动作
读取 a.txt 并给出结论"""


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


def _make_config(tmp_path, **overrides: str):
    env = {
        "WCA_CONTEXT_SUMMARIZE_WINDOW_TOKENS": "2000",
        "WCA_CONTEXT_SUMMARIZE_THRESHOLD_RATIO": "0.1",
        "WCA_CONTEXT_SUMMARIZE_KEEP_RECENT_STEPS": "1",
        "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
    }
    env.update(overrides)
    return load_config(environ=env, secret_file=None)


def _tool_call(call_id: str, name: str, args: dict) -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
    )


def _setup(tmp_path):
    workdir = tmp_path / "ws"
    workdir.mkdir()
    (workdir / "a.txt").write_text(
        "\n".join(f"line {index}: some content to make the context large" for index in range(160)),
        encoding="utf-8",
    )
    return workdir


async def test_threshold_summary_is_emitted_and_used_by_next_request(tmp_path):
    workdir = _setup(tmp_path)
    provider = ScriptedProvider(
        [
            _tool_call("c1", "read_file", {"path": "a.txt"}),
            _tool_call("c2", "read_file", {"path": "a.txt", "start_line": 1, "end_line": 10}),
            ProviderResponse(content=SUMMARY, model="fake"),
            ProviderResponse(content="完成", model="fake", usage=Usage(input_tokens=10, output_tokens=5)),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=_make_config(tmp_path),
    )
    turn_id, _ = engine.begin_turn(session.id, "读取 a.txt 并总结")
    await engine.run_turn(session.id, turn_id)

    summarized = [e for e in session.events if e.type == "context/summarized"]
    assert len(summarized) == 1
    payload = summarized[0].payload
    assert payload["trigger"] == "threshold"
    assert payload["self_check_passed"] is True
    assert payload["summary"] == SUMMARY
    assert payload["before_tokens"] > payload["after_tokens"]
    assert payload["up_to_seq"] > 0
    assert payload["turn_id"] == turn_id

    # 第 3 次调用是摘要（不带工具），第 4 次是摘要后的主请求
    assert len(provider.calls) == 4
    assert provider.calls[2]["tools"] == []
    main_messages = provider.calls[3]["messages"]
    assert "此前上下文摘要" in main_messages[1]["content"]
    assert SUMMARY in main_messages[1]["content"]
    assert not any(
        message.get("role") == "tool" and "line 159" in str(message.get("content"))
        for message in main_messages
    )
    assert any(e.type == "turn/finished" and e.payload["stop_reason"] == "end_turn" for e in session.events)


async def test_summary_failing_self_check_retries_once_then_keeps_original(tmp_path):
    workdir = _setup(tmp_path)
    bad = "## 任务目标\n读取 a.txt\n## 已确认结论\n无"
    provider = ScriptedProvider(
        [
            _tool_call("c1", "read_file", {"path": "a.txt"}),
            _tool_call("c2", "read_file", {"path": "a.txt", "start_line": 1, "end_line": 10}),
            ProviderResponse(content=bad, model="fake"),
            ProviderResponse(
                content=SUMMARY.replace("未改动文件", "改了 missing.py"),
                model="fake",
            ),
            ProviderResponse(content="完成", model="fake"),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=_make_config(tmp_path),
    )
    turn_id, _ = engine.begin_turn(session.id, "读取 a.txt 并总结")
    await engine.run_turn(session.id, turn_id)

    summary_calls = [call for call in provider.calls if call["tools"] == []]
    assert len(summary_calls) == 2
    assert "自检" in summary_calls[1]["messages"][-1]["content"]

    summarized = [e for e in session.events if e.type == "context/summarized"]
    assert len(summarized) == 1
    assert summarized[0].payload["self_check_passed"] is False
    assert summarized[0].payload["summary"] == ""
    errors = [e for e in session.events if e.type == "error/raised"]
    assert errors and errors[-1].payload["code"] == "SUMMARY_FAILED"

    # 保留原上下文：主请求里没有注入摘要消息
    main_messages = provider.calls[-1]["messages"]
    assert not any("此前上下文摘要" in str(m.get("content")) for m in main_messages)
    assert any(message.get("role") == "tool" for message in main_messages)
    assert any(e.type == "turn/finished" and e.payload["stop_reason"] == "end_turn" for e in session.events)


async def test_real_usage_above_threshold_triggers_summary(tmp_path):
    workdir = _setup(tmp_path)
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="read_file", args={"path": "a.txt"}),),
                model="fake",
                finish_reason="tool_use",
                usage=Usage(input_tokens=30000, output_tokens=10),
            ),
            ProviderResponse(content=SUMMARY, model="fake"),
            ProviderResponse(content="完成", model="fake"),
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workdir))
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(FakeWorld()),
        provider=provider,
        config=_make_config(
            tmp_path,
            WCA_CONTEXT_SUMMARIZE_WINDOW_TOKENS="32768",
            WCA_CONTEXT_SUMMARIZE_THRESHOLD_RATIO="0.75",
            WCA_CONTEXT_SUMMARIZE_KEEP_RECENT_STEPS="0",
        ),
    )
    turn_id, _ = engine.begin_turn(session.id, "读取 a.txt 并总结")
    await engine.run_turn(session.id, turn_id)

    # 估算值远低于阈值，但上一次请求真实 input_tokens 已越过阈值，仍应触发摘要
    assert len(provider.calls) == 3
    assert provider.calls[1]["tools"] == []
    summarized = [e for e in session.events if e.type == "context/summarized"]
    assert len(summarized) == 1
    assert summarized[0].payload["trigger"] == "threshold"
    assert summarized[0].payload["self_check_passed"] is True
