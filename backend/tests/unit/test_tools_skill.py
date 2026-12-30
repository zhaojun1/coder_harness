"""F-30 read_skill 工具：已知/未知名称、已加载计数与上限。"""

from __future__ import annotations

import pytest

from app.context.skills import Skill, SkillLibrary
from app.context.trim import estimate_tokens
from app.tools import build_default_registry

pytestmark = pytest.mark.unit


def _library() -> SkillLibrary:
    return SkillLibrary(
        [
            Skill("tdd", "测试驱动开发", "# TDD\n先写测试再实现"),
            Skill("review", "代码审查", "# Review\n检查边界条件"),
        ]
    )


async def test_read_skill_returns_content_and_marks_new(tool_ctx):
    result = await build_default_registry(_library()).dispatch(
        "read_skill", tool_ctx, {"name": "tdd"}
    )
    assert result.ok is True
    assert result.text == "# TDD\n先写测试再实现"
    assert result.meta == {
        "skill": "tdd",
        "tokens": estimate_tokens("# TDD\n先写测试再实现"),
        "newly_loaded": True,
    }


async def test_read_skill_unknown_lists_available(tool_ctx):
    result = await build_default_registry(_library()).dispatch(
        "read_skill", tool_ctx, {"name": "nope"}
    )
    assert result.ok is False
    assert "tdd" in result.text and "review" in result.text


async def test_read_skill_honors_max_loaded_and_max_tokens(tool_ctx):
    registry = build_default_registry(_library(), max_loaded=1, max_tokens=1000)
    tool_ctx.loaded_skills = ("other",)
    full = await registry.dispatch("read_skill", tool_ctx, {"name": "tdd"})
    assert full.ok is False
    assert "上限" in full.text

    # 已加载过的技能重复读取不计入上限/预算，且不再视为新加载
    tool_ctx.loaded_skills = ("tdd",)
    again = await registry.dispatch("read_skill", tool_ctx, {"name": "tdd"})
    assert again.ok is True
    assert again.meta["newly_loaded"] is False

    tools_registry = build_default_registry(_library(), max_loaded=5, max_tokens=1)
    too_big = await tools_registry.dispatch("read_skill", tool_ctx, {"name": "review"})
    assert too_big.ok is False
    assert "预算" in too_big.text
