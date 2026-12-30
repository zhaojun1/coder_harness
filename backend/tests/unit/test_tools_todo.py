"""F-31 todo_write：全量覆盖、状态校验、同一时刻最多一个 in_progress。"""

from __future__ import annotations

import pytest

from app.tools import build_default_registry

pytestmark = pytest.mark.unit


async def test_todo_write_returns_full_list(tool_ctx):
    registry = build_default_registry()
    result = await registry.dispatch(
        "todo_write",
        tool_ctx,
        {
            "items": [
                {"id": "1", "content": "读代码", "status": "in_progress"},
                {"id": "2", "content": "写测试", "status": "pending"},
            ]
        },
    )
    assert result.ok is True
    assert result.meta["todo_items"] == [
        {"id": "1", "content": "读代码", "status": "in_progress"},
        {"id": "2", "content": "写测试", "status": "pending"},
    ]
    assert "已更新任务清单（2 项）" in result.text
    assert "[in_progress] 1：读代码" in result.text

    # 全量覆盖：第二次只传一项，meta 里就只剩这一项
    replaced = await registry.dispatch(
        "todo_write",
        tool_ctx,
        {"items": [{"id": "2", "content": "写测试", "status": "completed"}]},
    )
    assert replaced.ok is True
    assert replaced.meta["todo_items"] == [
        {"id": "2", "content": "写测试", "status": "completed"}
    ]


async def test_todo_write_rejects_multiple_in_progress(tool_ctx):
    result = await build_default_registry().dispatch(
        "todo_write",
        tool_ctx,
        {
            "items": [
                {"id": "1", "content": "a", "status": "in_progress"},
                {"id": "2", "content": "b", "status": "in_progress"},
            ]
        },
    )
    assert result.ok is False
    assert "最多一个 in_progress" in result.text


async def test_todo_write_rejects_invalid_items(tool_ctx):
    registry = build_default_registry()
    bad_status = await registry.dispatch(
        "todo_write",
        tool_ctx,
        {"items": [{"id": "1", "content": "a", "status": "done"}]},
    )
    assert bad_status.ok is False
    assert "status 只能是" in bad_status.text

    duplicate = await registry.dispatch(
        "todo_write",
        tool_ctx,
        {
            "items": [
                {"id": "1", "content": "a", "status": "pending"},
                {"id": "1", "content": "b", "status": "completed"},
            ]
        },
    )
    assert duplicate.ok is False
    assert "重复" in duplicate.text

    empty = await registry.dispatch(
        "todo_write",
        tool_ctx,
        {"items": [{"id": "", "content": "a", "status": "pending"}]},
    )
    assert empty.ok is False
