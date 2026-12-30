"""事件 → 模型消息的投影，以及上一轮非正常结束的提醒。"""

from __future__ import annotations

import json

import pytest

from app.context.messages import build_messages, reminders_from_events
from app.store.memory import SessionStore

pytestmark = pytest.mark.unit


@pytest.fixture()
def session():
    store = SessionStore()
    return store, store.create(workdir="/workspace/proj")


def test_system_message_comes_first(session):
    store, item = session
    messages = build_messages("系统提示", item.events, {})
    assert messages[0] == {"role": "system", "content": "系统提示"}


def test_user_and_assistant_messages(session):
    store, item = session
    store.append(item, "user/message", {"turn_id": "t1", "content": "你好"})
    store.append(item, "assistant/message", {"turn_id": "t1", "step": 1, "content": "在"})
    messages = build_messages("系统", item.events, {})
    assert messages[1] == {"role": "user", "content": "你好"}
    assert messages[2] == {"role": "assistant", "content": "在"}


def test_assistant_tool_calls_use_openai_shape(session):
    store, item = session
    store.append(
        item,
        "assistant/message",
        {
            "turn_id": "t1",
            "step": 1,
            "content": "",
            "tool_calls": [{"id": "c1", "name": "read_file", "args": {"path": "a.txt"}}],
        },
    )
    store.append(item, "tool/call_finished", {"tool_call_id": "c1", "ok": True})
    call = build_messages("系统", item.events, {})[1]["tool_calls"][0]
    assert call["id"] == "c1"
    assert call["type"] == "function"
    assert call["function"]["name"] == "read_file"
    assert json.loads(call["function"]["arguments"]) == {"path": "a.txt"}


def test_tool_calls_without_result_are_dropped(session):
    """F-06：中断后没跑完的工具调用不进消息，否则模型接口会因缺 tool 消息报错。"""
    store, item = session
    store.append(
        item,
        "assistant/message",
        {
            "turn_id": "t1",
            "step": 1,
            "content": "",
            "tool_calls": [
                {"id": "c1", "name": "read_file", "args": {}},
                {"id": "c2", "name": "glob", "args": {}},
            ],
        },
    )
    store.append(item, "tool/call_finished", {"tool_call_id": "c1", "ok": True})
    message = build_messages("系统", item.events, {})[1]
    assert [call["id"] for call in message["tool_calls"]] == ["c1"]


def test_result_of_an_earlier_batch_does_not_count_for_a_later_one(session):
    """同 id 的旧结果不能给后一批没执行的调用"补结果"。"""
    store, item = session
    for turn_id in ("t1", "t2"):
        store.append(
            item,
            "assistant/message",
            {
                "turn_id": turn_id,
                "step": 1,
                "content": "",
                "tool_calls": [{"id": "call-0", "name": "read_file", "args": {}}],
            },
        )
        if turn_id == "t1":
            store.append(item, "tool/call_finished", {"tool_call_id": "call-0", "ok": True})
    messages = build_messages("系统", item.events, {})
    assert "tool_calls" in messages[1]
    assert "tool_calls" not in messages[2]


def test_reminder_after_interrupted_turn(session):
    store, item = session
    store.append(item, "turn/interrupted", {"turn_id": "t1", "at_step": 1})
    assert "中断" in reminders_from_events(item.events, max_steps=50)[0]


def test_tool_result_prefers_full_text_from_cache(session):
    store, item = session
    store.append(
        item,
        "tool/call_finished",
        {"tool_call_id": "c1", "ok": True, "output_summary": "摘要"},
    )
    messages = build_messages("系统", item.events, {"c1": "完整输出"})
    assert messages[-1] == {"role": "tool", "tool_call_id": "c1", "content": "完整输出"}


def test_tool_result_falls_back_to_event_summary(session):
    store, item = session
    store.append(
        item,
        "tool/call_finished",
        {"tool_call_id": "c1", "ok": True, "output_summary": "摘要"},
    )
    messages = build_messages("系统", item.events, {})
    assert messages[-1]["content"] == "摘要"


def test_blocked_tool_becomes_tool_message_with_reason(session):
    store, item = session
    store.append(
        item,
        "tool/call_blocked",
        {"tool_call_id": "c1", "blocker": "path", "reason": "路径越出工作区"},
    )
    messages = build_messages("系统", item.events, {})
    assert messages[-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "路径越出工作区",
    }


def test_non_message_events_are_ignored(session):
    store, item = session
    store.append(item, "turn/started", {"turn_id": "t1", "user_seq": 2})
    store.append(item, "turn/finished", {"turn_id": "t1", "steps": 1, "stop_reason": "end_turn"})
    store.append(item, "sandbox/mode_changed", {"from": "container", "to": "host"})
    messages = build_messages("系统", item.events, {})
    assert len(messages) == 1  # 只有 system


def test_no_reminder_after_normal_turn(session):
    store, item = session
    store.append(item, "turn/finished", {"turn_id": "t1", "steps": 2, "stop_reason": "end_turn"})
    assert reminders_from_events(item.events, max_steps=50) == ()


def test_reminder_after_max_steps(session):
    store, item = session
    store.append(item, "turn/finished", {"turn_id": "t1", "steps": 50, "stop_reason": "max_steps"})
    reminders = reminders_from_events(item.events, max_steps=50)
    assert len(reminders) == 1
    assert "50/50" in reminders[0]


def test_reminder_after_budget_stop(session):
    store, item = session
    store.append(item, "turn/finished", {"turn_id": "t1", "steps": 3, "stop_reason": "budget"})
    assert "预算" in reminders_from_events(item.events, max_steps=50)[0]


def test_reminder_after_failed_turn(session):
    store, item = session
    store.append(item, "turn/failed", {"turn_id": "t1", "error_code": "AUTH_FAILED"})
    assert "AUTH_FAILED" in reminders_from_events(item.events, max_steps=50)[0]


def test_no_reminder_without_any_turn(session):
    _, item = session
    assert reminders_from_events(item.events, max_steps=50) == ()
