"""F-61 提示词组装：稳定前缀不漂移、改前缀必须升版本、动态后缀只放会变的东西。"""

from __future__ import annotations

import pytest

from app.context.prompt import (
    PROMPT_VERSION,
    DynamicState,
    SkillIndex,
    assemble_system_prompt,
    build_stable_prefix,
    main,
)
from app.tools import build_default_registry
from app.tools.base import ToolDefinition

pytestmark = pytest.mark.unit

# 稳定前缀的黄金哈希。前缀（含工具说明）一变它就变；变了必须升 PROMPT_VERSION 并更新这里，
# 否则指标变化无法归因到具体版本（docs/04-engine-context.md 3.1）。
GOLDEN_STABLE_SHA256 = "62fab6cb7f32293c60449e13e6e9986a7e0744c64d73c5246615cb861aa7ff3e"


@pytest.fixture()
def tools() -> list[ToolDefinition]:
    return build_default_registry().list_definitions()


def _tool(name: str, description: str = "说明") -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {}},
        risk="readonly",
    )


def test_stable_prefix_is_byte_identical_across_calls(tools):
    assert build_stable_prefix(tools) == build_stable_prefix(tools)


def test_tool_order_does_not_change_prefix(tools):
    assert build_stable_prefix(tools) == build_stable_prefix(list(reversed(tools)))


def test_prefix_has_required_sections(tools):
    prefix = build_stable_prefix(tools)
    for title in ("角色", "工作区", "工具", "安全边界", "输出规范"):
        assert f"## {title}" in prefix


def test_prefix_lists_every_tool_with_risk(tools):
    prefix = build_stable_prefix(tools)
    for tool in tools:
        assert f"- {tool.name}（" in prefix


def test_skills_section_only_when_skills_given(tools):
    assert "## 可用技能" not in build_stable_prefix(tools)
    prefix = build_stable_prefix(tools, [SkillIndex(name="review", description="审查代码")])
    assert "- review：审查代码" in prefix
    assert "正文按需加载" in prefix


def test_tool_set_change_changes_hash(tools):
    changed = [*tools, _tool("extra_tool")]
    assert (
        assemble_system_prompt(tools).stable_sha256
        != assemble_system_prompt(changed).stable_sha256
    )


def test_changing_prefix_requires_version_bump(tools):
    prompt = assemble_system_prompt(tools)
    assert prompt.version == PROMPT_VERSION
    assert prompt.stable_sha256 == GOLDEN_STABLE_SHA256, (
        "稳定前缀变了：请升 PROMPT_VERSION 并更新 GOLDEN_STABLE_SHA256"
    )


def test_state_changes_do_not_touch_stable_prefix(tools):
    base = assemble_system_prompt(tools, DynamicState())
    other = assemble_system_prompt(
        tools,
        DynamicState(
            steps_used=7,
            max_steps=50,
            budget_remaining_ratio=0.2,
            reminders=("换方案",),
        ),
    )
    assert base.stable == other.stable
    assert base.stable_sha256 == other.stable_sha256
    assert base.dynamic != other.dynamic


def test_dynamic_suffix_reports_steps_budget_and_reminders(tools):
    prompt = assemble_system_prompt(
        tools,
        DynamicState(
            steps_used=3,
            max_steps=50,
            budget_remaining_ratio=0.256,
            reminders=("同一工具已连续失败 3 次",),
        ),
    )
    assert "- 本轮已用 3/50 步" in prompt.dynamic
    assert "- 预算剩余 26%" in prompt.dynamic
    assert "- 提醒：同一工具已连续失败 3 次" in prompt.dynamic


def test_dynamic_suffix_omits_budget_when_unknown(tools):
    assert "预算" not in assemble_system_prompt(tools).dynamic


def test_dynamic_suffix_renders_todo_list(tools):
    prompt = assemble_system_prompt(
        tools,
        DynamicState(
            todos=(
                {"id": "1", "content": "读代码", "status": "completed"},
                {"id": "2", "content": "写测试", "status": "in_progress"},
            )
        ),
    )
    assert "任务清单" in prompt.dynamic
    assert "- [completed] 1：读代码" in prompt.dynamic
    assert "- [in_progress] 2：写测试" in prompt.dynamic
    assert "- [completed] 1：读代码" not in prompt.stable


def test_render_puts_stable_before_dynamic(tools):
    prompt = assemble_system_prompt(tools, DynamicState(steps_used=1))
    rendered = prompt.render()
    assert rendered.startswith(prompt.stable)
    assert rendered.endswith(prompt.dynamic)


def test_main_prints_version_and_hash(tools, capsys):
    main()
    out = capsys.readouterr().out
    assert f"PROMPT_VERSION={PROMPT_VERSION}" in out
    assert f"stable_sha256={assemble_system_prompt(tools).stable_sha256}" in out
