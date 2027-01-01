"""F-26 规则裁剪：截断、去重、占位、失败收敛、死循环提醒。"""

from __future__ import annotations

from app.context.trim import apply_rule_trim, estimate_tokens
from app.store.base import Event


def _event(seq: int, type_: str, payload: dict) -> Event:
    return Event(
        event_id=f"e{seq}",
        session_id="s",
        seq=seq,
        ts="2026-12-17T00:00:00.000+00:00",
        type=type_,
        schema_version=1,
        payload=payload,
    )


def _tool_events(*, step: int = 1, name: str = "read_file", args=None, ok: bool = True):
    args = args or {"path": "a.txt"}
    return [
        _event(
            1,
            "assistant/message",
            {
                "turn_id": "t",
                "step": step,
                "content": "",
                "tool_calls": [
                    {"id": "c1", "name": name, "args": args},
                    {"id": "c2", "name": name, "args": args},
                ],
            },
        ),
        _event(
            2,
            "tool/call_requested",
            {
                "turn_id": "t",
                "step": step,
                "tool_call_id": "c1",
                "name": name,
                "args": args,
            },
        ),
        _event(
            3,
            "tool/call_requested",
            {
                "turn_id": "t",
                "step": step,
                "tool_call_id": "c2",
                "name": name,
                "args": args,
            },
        ),
        _event(
            4,
            "tool/call_finished",
            {"tool_call_id": "c1", "ok": ok, "error_code": None},
        ),
        _event(
            5,
            "tool/call_finished",
            {"tool_call_id": "c2", "ok": ok, "error_code": None},
        ),
    ]


def _defaults(**overrides):
    values = {
        "head_lines": 200,
        "tail_lines": 50,
        "keep_recent_steps": 5,
        "dedup_enabled": True,
        "loop_threshold": 3,
        "current_step": 2,
    }
    values.update(overrides)
    return values


def test_truncate_keeps_head_and_tail_lines():
    content = "\n".join(f"line {i}" for i in range(1, 11))
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "tool", "tool_call_id": "c1", "content": content},
    ]
    result = apply_rule_trim(
        messages,
        _tool_events(),
        **_defaults(head_lines=2, tail_lines=1, loop_threshold=0),
    )
    assert result.changed
    assert result.strategies == ["truncate"]
    trimmed = result.messages[1]["content"]
    assert trimmed.splitlines() == [
        "line 1",
        "line 2",
        "… [7 lines omitted] …",
        "line 10",
    ]
    assert result.after_tokens < result.before_tokens
    assert result.dropped_items == 1
    # 原消息不被原地修改
    assert messages[1]["content"] == content


def test_duplicate_read_is_replaced_with_step_reference():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "content": "same content"},
        {"role": "tool", "tool_call_id": "c2", "content": "same content"},
    ]
    result = apply_rule_trim(messages, _tool_events(), **_defaults())
    assert result.changed
    assert "dedup" in result.strategies
    assert result.messages[0]["content"] == "same content"
    assert result.messages[1]["content"] == "已读取，未变化（见步骤 1）"


def test_duplicate_search_results_are_deduped():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "content": "没有匹配"},
        {"role": "tool", "tool_call_id": "c2", "content": "没有匹配"},
    ]
    events = _tool_events(name="grep", args={"pattern": "x"}, ok=True)
    result = apply_rule_trim(messages, events, **_defaults())
    assert "dedup" in result.strategies
    assert result.messages[0]["content"] == "没有匹配"
    assert result.messages[1]["content"] == "已读取，未变化（见步骤 1）"


def test_old_tool_result_becomes_placeholder():
    messages = [
        {"role": "tool", "tool_call_id": "c1", "content": "old result"},
        {"role": "tool", "tool_call_id": "c2", "content": "old result too"},
    ]
    events = _tool_events()
    events += [
        _event(
            6,
            "assistant/message",
            {
                "turn_id": "t",
                "step": 8,
                "content": "",
                "tool_calls": [
                    {"id": "c3", "name": "read_file", "args": {"path": "b.txt"}}
                ],
            },
        ),
        _event(
            7,
            "tool/call_requested",
            {
                "turn_id": "t",
                "step": 8,
                "tool_call_id": "c3",
                "name": "read_file",
                "args": {"path": "b.txt"},
            },
        ),
        _event(8, "tool/call_finished", {"tool_call_id": "c3", "ok": True}),
    ]
    messages.append({"role": "tool", "tool_call_id": "c3", "content": "recent"})
    result = apply_rule_trim(
        messages,
        events,
        **_defaults(current_step=8, keep_recent_steps=5, loop_threshold=0),
    )
    # 步骤 1 < 8-5=3 → 占位并保留摘录；步骤 8 保留
    assert result.messages[0]["content"] == "工具 read_file 已执行（步骤 1）；结果摘录：old result"
    assert result.messages[1]["content"] == "工具 read_file 已执行（步骤 1）；结果摘录：old result too"
    assert result.messages[2]["content"] == "recent"
    assert "placeholder" in result.strategies


def test_consecutive_failures_collapse_but_keep_last_error():
    events = []
    calls = [{"id": f"f{i}", "name": "bash", "args": {"command": "false"}} for i in range(3)]
    events.append(
        _event(1, "assistant/message", {"turn_id": "t", "step": 1, "content": "", "tool_calls": calls})
    )
    for i in range(3):
        events.append(
            _event(
                2 + i,
                "tool/call_requested",
                {
                    "turn_id": "t",
                    "step": 1,
                    "tool_call_id": f"f{i}",
                    "name": "bash",
                    "args": {"command": "false"},
                },
            )
        )
    for i in range(3):
        events.append(
            _event(
                5 + i,
                "tool/call_finished",
                {"tool_call_id": f"f{i}", "ok": False, "error_code": "EXIT_1"},
            )
        )
    messages = [
        {"role": "tool", "tool_call_id": f"f{i}", "content": f"error {i}"}
        for i in range(3)
    ]
    result = apply_rule_trim(
        messages, events, **_defaults(head_lines=200, tail_lines=50, loop_threshold=0)
    )
    assert "collapse_failures" in result.strategies
    assert "已折叠" in result.messages[0]["content"]
    assert "已折叠" in result.messages[1]["content"]
    assert result.messages[2]["content"] == "error 2"
    assert result.dropped_items == 2


def test_repeated_identical_calls_inject_loop_reminder():
    calls = [{"id": f"l{i}", "name": "grep", "args": {"pattern": "x"}} for i in range(3)]
    events = [
        _event(
            1,
            "assistant/message",
            {"turn_id": "t", "step": 1, "content": "", "tool_calls": calls},
        )
    ]
    for i in range(3):
        events.append(
            _event(
                2 + i,
                "tool/call_requested",
                {
                    "turn_id": "t",
                    "step": 1,
                    "tool_call_id": f"l{i}",
                    "name": "grep",
                    "args": {"pattern": "x"},
                },
            )
        )
    for i in range(3):
        events.append(
            _event(5 + i, "tool/call_finished", {"tool_call_id": f"l{i}", "ok": True})
        )
    messages = [
        {"role": "tool", "tool_call_id": f"l{i}", "content": f"result {i}"}
        for i in range(3)
    ]
    result = apply_rule_trim(messages, events, **_defaults(loop_threshold=3))
    assert result.strategies == ["loop"]
    last = result.messages[-1]
    assert last["role"] == "system"
    assert "重复调用同一工具" in last["content"]
    assert "3 次" in last["content"]
    assert "grep" in last["content"]


def test_interleaved_repeated_calls_still_trigger_loop_reminder():
    calls = [
        {"id": f"l{i}", "name": "grep", "args": {"pattern": "x" if i % 2 == 0 else "y"}}
        for i in range(5)
    ]
    events = [
        _event(
            1,
            "assistant/message",
            {"turn_id": "t", "step": 1, "content": "", "tool_calls": calls},
        )
    ]
    for i, call in enumerate(calls):
        events.append(
            _event(
                2 + i,
                "tool/call_requested",
                {
                    "turn_id": "t",
                    "step": 1,
                    "tool_call_id": f"l{i}",
                    "name": "grep",
                    "args": call["args"],
                },
            )
        )
    for i in range(5):
        events.append(
            _event(10 + i, "tool/call_finished", {"tool_call_id": f"l{i}", "ok": True})
        )
    messages = [
        {"role": "tool", "tool_call_id": f"l{i}", "content": "没有匹配"}
        for i in range(5)
    ]
    result = apply_rule_trim(
        messages,
        events,
        **_defaults(current_step=1, keep_recent_steps=5, loop_threshold=3),
    )
    assert "loop" in result.strategies
    assert "3 次重复调用同一工具" in result.messages[-1]["content"]


def test_small_context_is_untouched():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "tool", "tool_call_id": "c2", "content": "different"},
    ]
    result = apply_rule_trim(messages, _tool_events(), **_defaults())
    assert not result.changed
    assert result.strategies == []
    assert result.messages == messages
    assert result.before_tokens == result.after_tokens
    assert estimate_tokens("abcde") == 1
    assert estimate_tokens("没有匹配") == 4
