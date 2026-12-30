"""F-29 compact 工具：参数校验与引擎回调转发。"""

from __future__ import annotations

import pytest

from app.tools import build_default_registry
from app.tools.base import ToolOutput

pytestmark = pytest.mark.unit


async def test_compact_tool_fails_without_engine_callback(tool_ctx):
    result = await build_default_registry().dispatch(
        "compact", tool_ctx, {"reason": "阶段完成"}
    )
    assert result.ok is False
    assert "不支持" in result.text


async def test_compact_tool_forwards_reason_to_engine(tool_ctx):
    seen: list[str] = []

    async def callback(reason: str) -> ToolOutput:
        seen.append(reason)
        return ToolOutput(
            ok=True,
            text="已压缩上下文",
            meta={"before_tokens": 100, "after_tokens": 40},
        )

    tool_ctx.compact_callback = callback
    result = await build_default_registry().dispatch(
        "compact", tool_ctx, {"reason": "定位完 bug"}
    )
    assert result.ok is True
    assert result.meta == {"before_tokens": 100, "after_tokens": 40}
    assert seen == ["定位完 bug"]

    bad = await build_default_registry().dispatch(
        "compact", tool_ctx, {"reason": 123}
    )
    assert bad.ok is False
    assert "reason 必须是字符串" in bad.text
