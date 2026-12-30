"""F-28 摘要自洽自检与摘要消息投影。"""

from __future__ import annotations

import pytest

from app.context.messages import build_messages, summary_message
from app.context.summarize import (
    SUMMARY_SECTIONS,
    build_summary_messages,
    check_summary,
    parse_summary_sections,
)
from app.store.memory import SessionStore

pytestmark = pytest.mark.unit


def _valid_summary(next_step: str = "继续修改 a.txt", unresolved: str = "无") -> str:
    return "\n".join(
        [
            "## 任务目标",
            "修改 a.txt 的说明文字",
            "## 已确认结论",
            "文件里有两行内容",
            "## 已改文件与关键位置",
            "a.txt 第 1 行",
            "## 工作区状态",
            "工作区干净",
            "## 未解决问题",
            unresolved,
            "## 下一步动作",
            next_step,
        ]
    )


def test_valid_summary_passes_self_check(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    ok, reason = check_summary(_valid_summary(), workdir=tmp_path)
    assert ok, reason


def test_missing_or_empty_section_fails():
    ok, reason = check_summary("## 任务目标\n做点什么\n## 已确认结论\n无")
    assert not ok
    assert "缺少段落" in reason
    ok, reason = check_summary(_valid_summary().replace("工作区干净", ""))
    assert not ok
    assert "段落为空" in reason


def test_nonexistent_file_reference_fails(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    ok, reason = check_summary(_valid_summary(next_step="继续修改 missing.py"), workdir=tmp_path)
    assert not ok
    assert "missing.py" in reason


def test_next_step_must_match_unresolved(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    ok, reason = check_summary(
        _valid_summary(next_step="无", unresolved="还需要确认 a.txt 的编码"), workdir=tmp_path
    )
    assert not ok
    assert "不一致" in reason


def test_parse_sections_keeps_fixed_order_members():
    sections = parse_summary_sections(_valid_summary())
    assert list(sections) == list(SUMMARY_SECTIONS)


def test_build_summary_messages_skips_primary_system_prompt():
    messages = [
        {"role": "system", "content": "主系统提示词"},
        {"role": "system", "content": "此前上下文摘要（已压缩）：\n旧摘要"},
        {"role": "user", "content": "读 a.txt"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "文件内容"},
    ]
    prompt = build_summary_messages(messages)
    assert prompt[0]["role"] == "system"
    user = prompt[1]["content"]
    assert "主系统提示词" not in user
    assert "旧摘要" in user
    assert "文件内容" in user
    assert "read_file" in user


def test_build_messages_replaces_old_events_with_summary():
    store = SessionStore()
    session = store.create(workdir="/workspace/proj")
    store.append(session, "user/message", {"turn_id": "t1", "content": "旧问题"})
    store.append(session, "assistant/message", {"turn_id": "t1", "step": 1, "content": "旧回复"})
    boundary = session.events[-1].seq
    store.append(
        session,
        "context/summarized",
        {
            "turn_id": "t1",
            "step": 2,
            "trigger": "threshold",
            "before_tokens": 100,
            "after_tokens": 30,
            "self_check_passed": True,
            "summary": _valid_summary(),
            "up_to_seq": boundary,
        },
    )
    store.append(session, "user/message", {"turn_id": "t2", "content": "新问题"})
    messages = build_messages("系统", session.events, {})
    assert messages[0] == {"role": "system", "content": "系统"}
    assert messages[1] == summary_message(_valid_summary())
    assert messages[2] == {"role": "user", "content": "新问题"}
    assert not any(message.get("content") == "旧问题" for message in messages)


def test_failed_summary_is_ignored_by_build_messages():
    store = SessionStore()
    session = store.create(workdir="/workspace/proj")
    store.append(session, "user/message", {"turn_id": "t1", "content": "问题"})
    store.append(
        session,
        "context/summarized",
        {
            "turn_id": "t1",
            "step": 1,
            "trigger": "threshold",
            "before_tokens": 100,
            "after_tokens": 100,
            "self_check_passed": False,
            "summary": "",
            "up_to_seq": 1,
        },
    )
    messages = build_messages("系统", session.events, {})
    assert [message["role"] for message in messages] == ["system", "user"]
    assert "此前上下文摘要" not in messages[-1]["content"]
